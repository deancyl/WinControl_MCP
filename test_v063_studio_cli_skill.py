"""WinControl_MCP v0.6.3 unit tests: `studio` CLI subcommand, `image --batch-file` dispatch,
and Skill v0.6.3 omni-media routing guidance.
"""

from __future__ import annotations

import io
import json
import sys
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import delegate_cli  # noqa: E402
import host_skills_installer as hsi  # noqa: E402


class TestV063StudioCliAndSkill(unittest.TestCase):
    def test_01_studio_parser_and_dispatch(self) -> None:
        parser = delegate_cli.build_parser()
        ns = parser.parse_args([
            "studio",
            "--manifest", "jobs/campaign.json",
            "--cwd", "D:/work/demo",
            "--output-dir", "outputs/demo",
            "--account", "acc1",
            "--resume",
            "--dry-run",
            "--show-browser",
            "--min-px", "1024",
            "--degraded-retry", "2",
            "--format", "json",
        ])
        self.assertEqual(ns.manifest, "jobs/campaign.json")
        self.assertEqual(ns.cwd, "D:/work/demo")
        self.assertEqual(ns.output_dir, "outputs/demo")
        self.assertEqual(ns.account, "acc1")
        self.assertIs(ns.resume, True)
        self.assertTrue(ns.dry_run)
        self.assertTrue(ns.show_browser)
        self.assertEqual(ns.min_px, 1024)
        self.assertEqual(ns.degraded_retry, 2)

        ns_no_res = parser.parse_args(["studio", "--manifest", "m.json", "--no-resume"])
        self.assertIs(ns_no_res.resume, False)

        ns_def = parser.parse_args(["studio", "--manifest", "m.json"])
        self.assertIsNone(ns_def.resume)

        with self.assertRaises(SystemExit):
            parser.parse_args(["studio", "--manifest", "m.json", "--resume", "--no-resume"])

        captured: dict = {}

        def _fake_run_studio_manifest(manifest_path: str, **kwargs):
            captured["manifest_path"] = manifest_path
            captured.update(kwargs)
            return 0, {"ok": True, "total": 2, "succeeded": 2, "failed_ids": []}

        fake_mod = types.ModuleType("studio_runner")
        fake_mod.run_studio_manifest = _fake_run_studio_manifest  # type: ignore[attr-defined]

        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"studio_runner": fake_mod}):
            with redirect_stdout(buf):
                rc = delegate_cli.cmd_studio(ns)

        self.assertEqual(rc, 0)
        self.assertEqual(captured["manifest_path"], "jobs/campaign.json")
        self.assertEqual(captured["cwd"], "D:/work/demo")
        self.assertEqual(captured["output_dir"], "outputs/demo")
        self.assertEqual(captured["account"], "acc1")
        self.assertIs(captured["resume"], True)
        self.assertTrue(captured["dry_run"])
        self.assertTrue(captured["show_browser"])
        self.assertEqual(captured["min_px"], 1024)
        self.assertEqual(captured["degraded_retry"], 2)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["total"], 2)

    def test_02_image_batch_file_parser_and_dispatch(self) -> None:
        parser = delegate_cli.build_parser()
        ns = parser.parse_args([
            "image",
            "--batch-file", "jobs/covers.json",
            "--cwd", "D:/work/demo",
            "--output-dir", "outputs/covers",
            "--account", "acc1",
            "--engine", "flow",
            "--aspect", "16:9",
            "--resolution", "2k",
            "--style", "editorial",
            "--no-text",
            "--resume",
            "--dry-run",
            "--show-browser",
            "--min-px", "1024",
            "--degraded-retry", "1",
            "--format", "json",
        ])
        self.assertEqual(ns.batch_file, "jobs/covers.json")
        self.assertTrue(ns.dry_run)
        self.assertEqual(ns.min_px, 1024)
        self.assertEqual(ns.degraded_retry, 1)

        captured: dict = {}

        def _fake_run_batch(batch_path: str, **kwargs):
            captured["batch_path"] = batch_path
            captured.update(kwargs)
            return 1, {"ok": False, "total": 3, "failed": 1, "failed_ids": ["j2"]}

        fake_mod = types.ModuleType("studio_runner")
        fake_mod.run_image_batch_file = _fake_run_batch  # type: ignore[attr-defined]

        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"studio_runner": fake_mod}):
            with redirect_stdout(buf):
                rc = delegate_cli.cmd_image(ns)

        self.assertEqual(rc, 1)
        self.assertEqual(captured["batch_path"], "jobs/covers.json")
        self.assertEqual(captured["engine"], "flow")
        self.assertEqual(captured["aspect"], "16:9")
        self.assertEqual(captured["resolution"], "2k")
        self.assertEqual(captured["style"], "editorial")
        self.assertTrue(captured["no_text"])
        self.assertIs(captured["resume"], True)
        self.assertTrue(captured["dry_run"])
        self.assertTrue(captured["show_browser"])
        self.assertEqual(captured["min_px"], 1024)
        self.assertEqual(captured["degraded_retry"], 1)
        self.assertEqual(json.loads(buf.getvalue())["failed_ids"], ["j2"])

        # --no-resume overrides to False
        ns_no = parser.parse_args(["image", "--batch-file", "jobs/covers.json", "--no-resume"])
        captured.clear()
        with mock.patch.dict(sys.modules, {"studio_runner": fake_mod}):
            with redirect_stdout(io.StringIO()):
                delegate_cli.cmd_image(ns_no)
        self.assertIs(captured["resume"], False)

    def test_03_single_image_resume_preserved_when_no_batch_file(self) -> None:
        parser = delegate_cli.build_parser()
        ns = parser.parse_args(["image", "--task", "warmer light", "--resume", "last"])
        self.assertEqual(ns.batch_file, "")
        self.assertEqual(ns.resume, "last")
        with mock.patch.object(delegate_cli, "cmd_delegate", return_value=0) as dl_spy:
            rc = delegate_cli.cmd_image(ns)
        self.assertEqual(rc, 0)
        dl_spy.assert_called_once()
        self.assertEqual(dl_spy.call_args[0][0].resume, "last")
        self.assertEqual(dl_spy.call_args[0][0].mode, "image")

    def test_04_skill_version_063_and_omni_media_routing_rules(self) -> None:
        self.assertEqual(hsi.SKILL_VERSION, "0.6.3")
        cli_bat = ROOT / "wincontrol.bat"
        for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
            txt = hsi._render_unified_skill(ag, cli_bat)
            self.assertIn('version: "0.6.3"', txt, ag)
            for token in (
                "全能多媒体模式",
                "wincontrol image --batch-file",
                "wincontrol studio --manifest",
                "studio_summary.json",
                "failed_ids",
                "degraded_ids",
                "results[].path",
                "for",
            ):
                self.assertIn(token, txt, f"{ag} missing {token}")


if __name__ == "__main__":
    unittest.main()
