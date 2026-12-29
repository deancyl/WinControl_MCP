"""WinControl_MCP v0.6.1 — Canvas & Deep Research mode tests.

Covers:
1. Tool switching (`canvas` / `deep_research`), whitelist/exclusion guard, secondary confirmation, TimeoutError safety.
2. Lossless Canvas artifact extraction (textarea, Monaco, pre>code, code-view toggle) without stripping HTML/SVG.
3. Structural close checks & truncation detection (WeChat `wx-article-content`, balanced `<svg>`, Markdown fences).
4. Versioned atomic save (`v1` -> `v2` non-overwriting) and zero-context-echo `summarize_for_stdout`.
5. `cdp_driver.run_gemini_web_turn` integration:
   - Default `tool="none"` backwards compatibility.
   - `tool_switch_unconfirmed` fail-closed vs `--allow-tool-fallback` transparent reason.
   - Canvas streaming heartbeat prevents `idle_timeout` while main chat is static.
   - `harvest_gemini_conversation` zero-quota Canvas artifact harvest.
6. Markdown code-fence preservation helper JS sanity.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import cdp_canvas
import cdp_driver


class _FakeCdp:
    def __init__(self, eval_handler=None, *, fail_click: bool = False) -> None:
        self.eval_handler = eval_handler
        self.fail_click = fail_click
        self.calls: list[tuple[str, Any]] = []
        self.closed = False

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        self.calls.append(("send", method))
        return {}

    def eval_js(self, js: str, await_promise: bool = False, timeout: float = 8.0) -> Any:
        self.calls.append(("eval_js", js[:80]))
        if self.eval_handler is None:
            return None
        return self.eval_handler(js)

    def mouse_click(self, x: float, y: float) -> None:
        self.calls.append(("mouse_click", (x, y)))
        if self.fail_click:
            raise TimeoutError("Input.dispatchMouseEvent timed out")

    def press_key(self, key: str, code: str, keycode: int) -> None:
        self.calls.append(("press_key", key))

    def ensure_window_visible(self, sleep_fn=None) -> bool:
        return True

    def close(self) -> None:
        self.closed = True


SAMPLE_WX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>测试公众号长文</title></head>
<body>
<section id="wx-article-content" style="max-width:677px;margin:0 auto;">
  <h1 style="font-size:22px;">巴菲特价值投资实操</h1>
  <p style="font-size:15px;">正文内容保留完整内联样式。</p>
  <svg viewBox="0 0 600 200" xmlns="http://www.w3.org/2000/svg">
    <rect x="0" y="0" width="600" height="200" fill="#f5f5f5" />
    <text x="20" y="40">信息图节点</text>
  </svg>
</section>
</body>
</html>"""


class TestCanvasHelpers(unittest.TestCase):
    def test_normalize_tool_name(self) -> None:
        self.assertEqual(cdp_canvas.normalize_tool_name(""), "none")
        self.assertEqual(cdp_canvas.normalize_tool_name(None), "none")
        self.assertEqual(cdp_canvas.normalize_tool_name("canvas"), "canvas")
        self.assertEqual(cdp_canvas.normalize_tool_name("画布"), "canvas")
        self.assertEqual(cdp_canvas.normalize_tool_name("deep-research"), "deep_research")
        self.assertEqual(cdp_canvas.normalize_tool_name("Deep Research"), "deep_research")
        self.assertEqual(cdp_canvas.normalize_tool_name("深度研究"), "deep_research")
        self.assertEqual(cdp_canvas.normalize_tool_name("unknown_tool"), "none")

    def test_activate_tool_already_active(self) -> None:
        cdp = _FakeCdp(lambda js: True if "aria-pressed" in js else None)
        ok, detail = cdp_canvas.activate_tool_on_page(cdp, {}, "canvas", sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertEqual(detail, "already_active")

    def test_activate_tool_direct_button_confirmed(self) -> None:
        state = {"confirmed": False}

        def handler(js: str) -> Any:
            if "aria-pressed" in js and "pressed:" not in js:
                return state["confirmed"]
            if "pressed:" in js:
                return {"text": "Canvas", "pressed": False, "x": 100.0, "y": 200.0}
            return None

        cdp = _FakeCdp(handler)
        orig_click = cdp.mouse_click

        def click_and_confirm(x: float, y: float) -> None:
            orig_click(x, y)
            state["confirmed"] = True

        cdp.mouse_click = click_and_confirm  # type: ignore[assignment]
        ok, detail = cdp_canvas.activate_tool_on_page(cdp, {}, "canvas", sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertIn("activated_direct", detail)

    def test_activate_tool_via_menu_excludes_personalize_and_other_tools(self) -> None:
        state = {"active": False, "menu_calls": 0}
        menu_items = [
            {"text": "Personalize", "aria": "Personalize", "disabled": False, "checked": False, "x": 10, "y": 10},
            {"text": "Create image", "aria": "Create image", "disabled": False, "checked": False, "x": 20, "y": 20},
            {"text": "Deep Research", "aria": "Deep Research", "disabled": False, "checked": False, "x": 30, "y": 30},
            {"text": "Canvas", "aria": "Canvas", "disabled": False, "checked": False, "x": 40, "y": 40},
        ]

        def handler(js: str) -> Any:
            if "aria-pressed" in js and "pressed:" not in js:
                return state["active"]
            if "pressed:" in js:
                return None
            return None

        cdp = _FakeCdp(handler)
        orig_click = cdp.mouse_click

        def click_fn(x: float, y: float) -> None:
            orig_click(x, y)
            if (x, y) == (40, 40):
                state["active"] = True

        cdp.mouse_click = click_fn  # type: ignore[assignment]
        with patch.object(cdp_canvas.cdp_media, "_find_visible_element_point", return_value={"x": 5, "y": 5}), \
             patch.object(cdp_canvas.cdp_media, "_list_overlay_menu_items", return_value=menu_items):
            ok, detail = cdp_canvas.activate_tool_on_page(cdp, {}, "canvas", sleep_fn=lambda _: None)
        self.assertTrue(ok)
        self.assertEqual(detail, "activated:Canvas")
        self.assertNotIn(("mouse_click", (10, 10)), cdp.calls)
        self.assertNotIn(("mouse_click", (30, 30)), cdp.calls)

    def test_activate_tool_timeout_returns_false_gracefully(self) -> None:
        def handler(js: str) -> Any:
            if "pressed:" in js:
                return {"text": "Canvas", "pressed": False, "x": 100.0, "y": 200.0}
            return False

        cdp = _FakeCdp(handler, fail_click=True)
        ok, detail = cdp_canvas.activate_tool_on_page(cdp, {}, "canvas", sleep_fn=lambda _: None)
        self.assertFalse(ok)
        self.assertEqual(detail, "canvas_click_timeout")

    def test_close_checks_html_valid_and_truncated(self) -> None:
        checks, truncated = cdp_canvas.compute_close_checks(SAMPLE_WX_HTML, "html")
        self.assertFalse(truncated)
        self.assertTrue(checks["has_doctype"])
        self.assertTrue(checks["has_html_close"])
        self.assertTrue(checks["has_wx_section"])
        self.assertTrue(checks["wx_section_closed"])
        self.assertTrue(checks["svg_balanced"])

        # Missing </html> and </svg>
        bad_html = SAMPLE_WX_HTML.split("</svg>")[0]
        checks_bad, trunc_bad = cdp_canvas.compute_close_checks(bad_html, "html")
        self.assertTrue(trunc_bad)
        self.assertFalse(checks_bad["svg_balanced"])
        self.assertFalse(checks_bad["has_html_close"])
        self.assertFalse(checks_bad["wx_section_closed"])

    def test_close_checks_markdown_fences(self) -> None:
        checks_ok, trunc_ok = cdp_canvas.compute_close_checks("# Hi\n```py\nprint(1)\n```\n", "md")
        self.assertTrue(checks_ok["fence_balanced"])
        self.assertFalse(trunc_ok)

        checks_bad, trunc_bad = cdp_canvas.compute_close_checks("# Hi\n```py\nprint(1)\n", "md")
        self.assertFalse(checks_bad["fence_balanced"])
        self.assertTrue(trunc_bad)

    def test_save_canvas_artifact_versioning_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            a1 = cdp_canvas.save_canvas_artifact(
                SAMPLE_WX_HTML,
                title="巴菲特文章",
                fmt="html",
                output_dir=out_dir,
                artifact_name="buffett_article",
            )
            self.assertEqual(a1["version"], 1)
            self.assertTrue(Path(a1["path"]).is_file())
            self.assertFalse(a1["truncated"])
            self.assertEqual(Path(a1["path"]).read_text(encoding="utf-8"), SAMPLE_WX_HTML)

            updated = SAMPLE_WX_HTML.replace("信息图节点", "信息图节点v2")
            a2 = cdp_canvas.save_canvas_artifact(
                updated,
                title="巴菲特文章",
                fmt="html",
                output_dir=out_dir,
                artifact_name="buffett_article",
                prev_path=a1["path"],
            )
            self.assertEqual(a2["version"], 2)
            self.assertEqual(a2["prev_path"], a1["path"])
            self.assertNotEqual(a2["path"], a1["path"])
            self.assertIn("信息图节点", Path(a1["path"]).read_text(encoding="utf-8"))
            self.assertNotIn("信息图节点v2", Path(a1["path"]).read_text(encoding="utf-8"))
            self.assertIn("信息图节点v2", Path(a2["path"]).read_text(encoding="utf-8"))

    def test_summarize_for_stdout_strips_large_html(self) -> None:
        big_html = "<!DOCTYPE html><html><body>" + ("<p>正文</p>" * 3000) + "</body></html>"
        chat_meta = "标题建议：深度拆解\n封面建议：2.35:1 极简风\n" + big_html
        art = {"path": "outputs/articles/demo.html", "bytes": len(big_html.encode("utf-8")), "version": 1, "truncated": False}
        summary = cdp_canvas.summarize_for_stdout(chat_meta, [art])
        self.assertIn("标题建议：深度拆解", summary)
        self.assertIn("outputs/articles/demo.html", summary)
        self.assertNotIn("<!DOCTYPE html>", summary)
        self.assertLess(len(summary.encode("utf-8")), 1000)

    def test_extract_canvas_switches_code_view_and_preserves_svg(self) -> None:
        state = {"in_code": False}

        def handler(js: str) -> Any:
            if "hasCodeToggle" in js:
                return {"visible": True, "title": "测试公众号长文", "textLen": 500, "nodeCount": 20, "hasCodeToggle": True, "isCodeView": state["in_code"], "hasCopyBtn": True}
            if "code|代码" in js:
                return {"text": "代码", "x": 500.0, "y": 80.0}
            if "monaco-editor" in js:
                return {"title": "测试公众号长文", "content": SAMPLE_WX_HTML, "method": "pre_code"}
            return None

        cdp = _FakeCdp(handler)
        orig_click = cdp.mouse_click

        def click_fn(x: float, y: float) -> None:
            orig_click(x, y)
            if (x, y) == (500.0, 80.0):
                state["in_code"] = True

        cdp.mouse_click = click_fn  # type: ignore[assignment]
        art = cdp_canvas.extract_canvas_artifact_on_page(cdp, {}, sleep_fn=lambda _: None)
        self.assertIsNotNone(art)
        assert art is not None
        self.assertTrue(state["in_code"])
        self.assertEqual(art["format"], "html")
        self.assertEqual(art["extraction_method"], "pre_code")
        self.assertIn("<svg", art["content"])
        self.assertIn('id="wx-article-content"', art["content"])


class TestCdpDriverCanvasIntegration(unittest.TestCase):
    def test_probe_js_includes_canvas_and_fence_helper(self) -> None:
        js = cdp_driver._build_probe_js()
        self.assertIn("extractReplyWithFences", js)
        self.assertIn("canvasVisible", js)
        self.assertIn("canvasTextLen", js)
        self.assertIn("canvasNodeCount", js)

    def test_turn_fails_closed_when_canvas_unconfirmed_without_fallback(self) -> None:
        probe = {
            "readyState": "complete",
            "url": "https://gemini.google.com/u/0/app",
            "conversationId": "",
            "needsLogin": False,
            "hasCaptcha": False,
            "hasInput": True,
            "hasModePicker": False,
            "hasUiModeToggle": False,
            "editorTextLen": 0,
            "hasSendBtn": True,
            "sendEnabled": True,
            "isGenerating": False,
            "responseCount": 0,
            "userCount": 0,
            "lastReply": "",
            "canvasVisible": False,
            "canvasTextLen": 0,
            "canvasNodeCount": 0,
        }
        cdp = _FakeCdp(lambda js: probe if "conversationId" in js else False)
        with patch.object(cdp_canvas, "activate_tool_on_page", return_value=(False, "canvas_tool_not_found")):
            res = cdp_driver.run_gemini_web_turn(
                ws_url="ws://127.0.0.1:9223/fake",
                prompt="写一篇公众号文章",
                nonce="N1",
                tool="canvas",
                allow_tool_fallback=False,
                cdp_factory=lambda _: cdp,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "tool_switch_unconfirmed")
        self.assertEqual(res["tool_requested"], "canvas")
        self.assertEqual(res["tool_used"], "")
        self.assertEqual(res["tool_fallback_reason"], "canvas_tool_not_found")

    def test_turn_allows_fallback_and_reports_reason(self) -> None:
        probe = {
            "readyState": "complete",
            "url": "https://gemini.google.com/u/0/app/abc1234567",
            "conversationId": "abc1234567",
            "needsLogin": False,
            "hasCaptcha": False,
            "hasInput": True,
            "hasModePicker": False,
            "hasUiModeToggle": False,
            "editorTextLen": 0,
            "hasSendBtn": True,
            "sendEnabled": True,
            "isGenerating": False,
            "responseCount": 1,
            "userCount": 1,
            "lastReply": "[[[WC_RESULT_N2]]]ok[[[END_WC_RESULT_N2]]]",
            "canvasVisible": False,
            "canvasTextLen": 0,
            "canvasNodeCount": 0,
        }
        cdp = _FakeCdp(lambda js: probe)
        with patch.object(cdp_canvas, "activate_tool_on_page", return_value=(False, "canvas_tool_not_found")), \
             patch.object(cdp_driver, "_insert_mention_and_prompt", return_value=(True, False, "")), \
             patch.object(cdp_driver, "_submit_with_verification", return_value=(True, probe)):
            res = cdp_driver.run_gemini_web_turn(
                ws_url="ws://127.0.0.1:9223/fake",
                prompt="hello",
                nonce="N2",
                tool="canvas",
                allow_tool_fallback=True,
                cdp_factory=lambda _: cdp,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["tool_requested"], "canvas")
        self.assertEqual(res["tool_used"], "")
        self.assertEqual(res["tool_fallback_reason"], "canvas_tool_not_found")

    def test_canvas_streaming_heartbeat_prevents_idle_timeout_and_saves_artifact(self) -> None:
        # Baseline before submit has responseCount=0; subsequent polls show Canvas growing
        # while main chat lastReply stays static.
        init_probe = {
            "readyState": "complete",
            "url": "https://gemini.google.com/u/0/app",
            "conversationId": "",
            "needsLogin": False,
            "hasCaptcha": False,
            "hasInput": True,
            "hasModePicker": False,
            "hasUiModeToggle": False,
            "editorTextLen": 0,
            "hasSendBtn": True,
            "sendEnabled": True,
            "isGenerating": False,
            "responseCount": 0,
            "userCount": 0,
            "lastReply": "",
            "canvasVisible": False,
            "canvasTextLen": 0,
            "canvasNodeCount": 0,
        }
        states = []
        for i in range(6):
            states.append({
                "readyState": "complete",
                "url": "https://gemini.google.com/u/0/app/canvas12345",
                "conversationId": "canvas12345",
                "needsLogin": False,
                "hasCaptcha": False,
                "hasInput": True,
                "hasModePicker": False,
                "hasUiModeToggle": False,
                "editorTextLen": 0,
                "hasSendBtn": True,
                "sendEnabled": True,
                "isGenerating": i < 3,
                "responseCount": 1,
                "userCount": 1,
                "lastReply": "标题建议：测试标题\n封面建议：极简风",
                "canvasVisible": True,
                "canvasTextLen": 500 + i * 1000,
                "canvasNodeCount": 10 + i * 5,
            })
        idx = {"n": -2}

        def eval_fn(js: str) -> Any:
            if "conversationId" in js:
                if idx["n"] < 0:
                    idx["n"] += 1
                    return init_probe
                st = states[min(idx["n"], len(states) - 1)]
                idx["n"] += 1
                return st
            return None

        cdp = _FakeCdp(eval_fn)
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            with patch.object(cdp_canvas, "activate_tool_on_page", return_value=(True, "activated:Canvas")), \
                 patch.object(cdp_canvas, "extract_canvas_artifact_on_page", return_value={
                     "title": "测试公众号长文",
                     "format": "html",
                     "content": SAMPLE_WX_HTML,
                     "extraction_method": "code_view",
                 }), \
                 patch.object(cdp_driver, "_insert_mention_and_prompt", return_value=(True, False, "")), \
                 patch.object(cdp_driver, "_submit_with_verification", return_value=(True, states[0])):
                res = cdp_driver.run_gemini_web_turn(
                    ws_url="ws://127.0.0.1:9223/fake",
                    prompt="生成公众号HTML",
                    nonce="NCANV",
                    tool="canvas",
                    output_dir=out_dir,
                    artifact_name="wx_demo",
                    idle_timeout_sec=20.0,
                    timeout_sec=60.0,
                    cdp_factory=lambda _: cdp,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(res["status"], "completed", f"unexpected result: {res}")
            self.assertEqual(res["tool_used"], "canvas")
            self.assertEqual(len(res["artifacts"]), 1)
            art = res["artifacts"][0]
            self.assertEqual(art["format"], "html")
            self.assertFalse(art["truncated"])
            self.assertTrue(Path(art["path"]).is_file())
            self.assertEqual(Path(art["path"]).read_text(encoding="utf-8"), SAMPLE_WX_HTML)
            self.assertIn("标题建议：测试标题", res["reply"])
            self.assertNotIn("<!DOCTYPE html>", res["reply"])

    def test_harvest_canvas_artifact_zero_quota(self) -> None:
        st = {
            "url": "https://gemini.google.com/u/0/app/harvest12345",
            "needsLogin": False,
            "hasCaptcha": False,
            "isGenerating": False,
            "lastReply": "主聊天流仅保留标题建议",
            "canvasVisible": True,
        }
        cdp = _FakeCdp(lambda js: st)
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            with patch.object(cdp_canvas, "extract_canvas_artifact_on_page", return_value={
                "title": "历史Canvas",
                "format": "html",
                "content": SAMPLE_WX_HTML,
                "extraction_method": "pre_code",
            }):
                res = cdp_driver.harvest_gemini_conversation(
                    ws_url="ws://127.0.0.1:9223/fake",
                    tool="canvas",
                    output_dir=out_dir,
                    artifact_name="hist_wx",
                    wait_finish_sec=5.0,
                    cdp_factory=lambda _: cdp,
                    sleep_fn=lambda _: None,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["artifacts"]), 1)
            self.assertEqual(Path(res["artifacts"][0]["path"]).read_text(encoding="utf-8"), SAMPLE_WX_HTML)


class TestCliCanvasWiring(unittest.TestCase):
    def test_parser_accepts_canvas_flags_on_delegate_resume_harvest_worker(self) -> None:
        import delegate_cli
        parser = delegate_cli.build_parser()

        a_del = parser.parse_args(["delegate", "--task", "hi", "--tool", "canvas", "--allow-tool-fallback", "--artifact-name", "art1", "--output-dir", "outputs/wx"])
        self.assertEqual(a_del.tool, "canvas")
        self.assertTrue(a_del.allow_tool_fallback)
        self.assertEqual(a_del.artifact_name, "art1")
        self.assertEqual(a_del.output_dir, "outputs/wx")

        a_res = parser.parse_args(["resume", "last", "--task", "revise", "--tool", "canvas", "--artifact-name", "art1"])
        self.assertEqual(a_res.tool, "canvas")
        self.assertEqual(a_res.artifact_name, "art1")

        a_hv = parser.parse_args(["harvest", "last", "--tool", "canvas", "--output-dir", "outputs/wx", "--artifact-name", "art1"])
        self.assertEqual(a_hv.tool, "canvas")
        self.assertEqual(a_hv.output_dir, "outputs/wx")
        self.assertEqual(a_hv.artifact_name, "art1")

        a_wk = parser.parse_args(["_worker", "--task-id", "t1", "--tool", "deep_research", "--allow-tool-fallback", "--output-dir", "out", "--artifact-name", "dr1"])
        self.assertEqual(a_wk.tool, "deep_research")
        self.assertTrue(a_wk.allow_tool_fallback)
        self.assertEqual(a_wk.output_dir, "out")
        self.assertEqual(a_wk.artifact_name, "dr1")


if __name__ == "__main__":
    unittest.main()
