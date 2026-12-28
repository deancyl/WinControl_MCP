"""Offline unit tests for long prompt -> `.txt` attachment offload in bundle_fallback mode."""

from __future__ import annotations

import argparse
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import bundle_fallback
import cdp_driver
import cdp_media
import redaction
import worker_executor


class _DummyGw:
    def update_task(self, payload):
        return True, payload

    def report_done(self, payload):
        return True, payload


class _DummyCdp:
    def __init__(self, *, has_file_input: bool = True, chip_visible: bool = True) -> None:
        self.has_file_input = has_file_input
        self.chip_visible = chip_visible
        self.calls: list[str] = []

    def send(self, method: str, params=None, timeout: float = 10.0):
        self.calls.append(method)
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            return {"nodeId": 2 if self.has_file_input else 0}
        return {}

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 5.0):
        if "uploader-file-preview" in expr:
            if "|| false;" in expr:
                return self.chip_visible
            return True
        return None

    def pop_event(self, method: str):
        return None

    def mouse_click(self, x: float, y: float):
        pass

    def close(self):
        pass


class TestLongPromptTxtOffload(unittest.TestCase):
    def test_short_prompt_does_not_offload(self) -> None:
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt("short task", exec_mode="bundle_fallback"))
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt("a" * 5999, exec_mode="bundle_fallback"))
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt("line\n" * 119, exec_mode="bundle_fallback"))

    def test_long_chars_or_many_lines_offload_in_bundle_fallback(self) -> None:
        self.assertTrue(bundle_fallback.should_offload_prompt_to_txt("a" * 6000, exec_mode="bundle_fallback"))
        self.assertTrue(bundle_fallback.should_offload_prompt_to_txt("line\n" * 120, exec_mode="bundle_fallback"))
        # Setting max_chars <= 0 disables offload
        self.assertFalse(
            bundle_fallback.should_offload_prompt_to_txt("a" * 20000, exec_mode="bundle_fallback", max_chars=0)
        )

    def test_media_and_mcp_modes_never_offload(self) -> None:
        huge = "x" * 20000
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt(huge, exec_mode="image_gen"))
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt(huge, exec_mode="video_gen"))
        self.assertFalse(bundle_fallback.should_offload_prompt_to_txt(huge, exec_mode="mcp_duplex"))

    def test_write_sanitized_prompt_attachment_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            red = redaction.SecretRedactor()
            secret_tok = "Bearer sk-1234567890abcdefghijklmnop"
            p, count = bundle_fallback.write_sanitized_prompt_attachment(
                task_id="t_secret",
                prompt=f"请分析日志：{secret_tok}\n" + ("详情\n" * 10),
                redactor=red,
                out_dir=Path(td),
            )
            self.assertTrue(p.is_file())
            self.assertEqual(p.name, "prompt_t_secret.txt")
            content = p.read_text(encoding="utf-8")
            self.assertNotIn("sk-1234567890abcdefghijklmnop", content)
            self.assertGreaterEqual(count, 1)

    def test_attach_files_strict_non_image_returns_false_without_chip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "prompt_demo.txt"
            txt.write_text("hello", encoding="utf-8")
            cdp_no_chip = _DummyCdp(has_file_input=True, chip_visible=False)
            ok_strict = cdp_media._attach_files_to_page(
                cdp_no_chip, {}, [txt], strict_non_image=True, sleep_fn=lambda _: None
            )
            self.assertFalse(ok_strict)

            # Default legacy behavior stays True
            ok_legacy = cdp_media._attach_files_to_page(
                cdp_no_chip, {}, [txt], strict_non_image=False, sleep_fn=lambda _: None
            )
            self.assertTrue(ok_legacy)

            # When chip IS visible, strict mode returns True
            cdp_ok = _DummyCdp(has_file_input=True, chip_visible=True)
            self.assertTrue(
                cdp_media._attach_files_to_page(
                    cdp_ok, {}, [txt], strict_non_image=True, sleep_fn=lambda _: None
                )
            )

    def test_run_gemini_web_turn_falls_back_to_direct_prompt_on_upload_failure(self) -> None:
        submitted_prompts: list[str] = []

        def _fake_submit(cdp, selectors, probe, probe_js, mode_meta, **kwargs):
            submitted_prompts.append(str(kwargs.get("prompt") or ""))
            return {}, {}, "", None

        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "prompt_t1.txt"
            txt.write_text("long body", encoding="utf-8")
            with mock.patch.object(
                cdp_driver,
                "_prepare_turn_session",
                return_value=({"url": "https://gemini.google.com/app"}, {"resolved_model": "auto"}, False, "", {"status": "_attach_failed"}),
            ), mock.patch.object(cdp_driver, "_submit_turn_prompt", side_effect=_fake_submit), mock.patch.object(
                cdp_driver, "_poll_turn_until_done", return_value={"status": "completed", "exit_code": 0, "reply": "ok"}
            ):
                res = cdp_driver.run_gemini_web_turn(
                    ws_url="ws://dummy",
                    prompt="short header only",
                    nonce="n1",
                    attach_files=[txt],
                    strict_non_image_attach=True,
                    fallback_prompt_body="FULL ORIGINAL PROMPT BODY",
                    cdp_factory=lambda _: _DummyCdp(),
                    sleep_fn=lambda _: None,
                )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(submitted_prompts, ["FULL ORIGINAL PROMPT BODY"])

    def test_worker_bundle_fallback_populates_prompt_txt_and_fallback_body(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / ".runtime"
            ctx = worker_executor._WorkerRuntime(
                task_id="t_bundle_long",
                acc={"id": "acc1", "cdp_port": 9223},
                acc_id="acc1",
                exec_mode="bundle_fallback",
                port=9223,
                authuser=None,
                bmode="managed_profile",
                effective_cwd=Path(td),
                strategy={"ui_mode": "task", "thinking_level": "", "max_wait_sec": 120.0},
                live_prog={"ui_mode": "task", "thinking_level": "", "model": "", "mcp_calls": 0, "last_stderr_mono": 0.0},
                exec_started_mono=0.0,
                nonce="n1",
                start_tag="<<<S>>>",
                end_tag="<<<E>>>",
            )
            long_prompt = "分析以下日志：\n" + ("日志行 OK\n" * 150)
            fake_cli = mock.MagicMock()
            fake_cli.RUNTIME_DIR = rt_dir
            fake_cli.bundle_fallback = bundle_fallback
            with mock.patch.object(worker_executor, "_cli", return_value=fake_cli):
                rc = worker_executor._build_worker_prompt_and_attaches(
                    ctx,
                    {"prompt": long_prompt},
                    argparse.Namespace(context_file=[]),
                    {},
                    redaction.SecretRedactor(),
                    [],
                    _DummyGw(),
                    lambda _: None,
                )
            self.assertIsNone(rc)
            self.assertTrue(ctx.strict_non_image_attach)
            self.assertEqual(ctx.all_attaches[0].name, "prompt_t_bundle_long.txt")
            self.assertIn("prompt_t_bundle_long.txt", ctx.web_prompt)
            self.assertIn(long_prompt[:60], ctx.prompt_txt_fallback_body)
            self.assertLess(len(ctx.web_prompt), len(long_prompt))


if __name__ == "__main__":
    unittest.main()
