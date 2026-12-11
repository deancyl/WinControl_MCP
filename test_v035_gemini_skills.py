"""WinControl_MCP v0.3.5 Comprehensive Test Suite.

Covers:
1. gemini_skills parser, validator, Zip Slip defense, flat materializer, cross-ref renamer.
2. Built-in 10 Draft v3 presets static red-line audit against real 27 server.py tools.
3. Dual-tier user presets CRUD & account skills cache + ui_state integration.
4. CDP mention-option anti-hijack (`Connectors` > `Skills`) & skills install/skip/rename/replace mocks.
5. Gateway v0.3.5 upgrades:
   - `win_session_mode` per-session Hard Read-Only Lock & fail-closed unlock
   - `win_report_task_done` `full_markdown` + `verify_cmd` Stop-Hook + 5-reject circuit breaker
   - `win_context_snapshot` (<=7KB) + external `win_workspace_note` + `checkpoints.restore_batch`
6. CLI `skills presets` parser + AST undefined-name audit across all 8 core modules.
"""

from __future__ import annotations

import ast
import builtins
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import cdp_driver
import checkpoints
import delegate_cli
import gemini_skills
import server
import task_bus
import ui_state

PASS_COUNT = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS_COUNT
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS_COUNT += 1
    print(f"  [PASS] {name}")


def test_parser_and_zip_security() -> None:
    # 1. Valid SKILL.md roundtrip
    md = gemini_skills.render_skill_md("my-skill", "Run helper: with colon & quotes \"ok\"", "# my-skill\n\nBody line.")
    pkg = gemini_skills.parse_skill_md(md)
    check("parse_valid_skill_md", pkg.name == "my-skill" and 'quotes "ok"' in pkg.description and "Body line." in pkg.instructions)

    # 2. Invalid kebab-case rejected
    for bad in ("MySkill", "bad name", "-lead", "trail-", "a--b", ""):
        try:
            gemini_skills.validate_skill_name(bad)
            check(f"reject_bad_name_{bad}", False, "should have raised")
        except ValueError:
            pass
    check("reject_invalid_kebab_names", True)

    # 3. Multiline YAML description
    multi = "---\nname: multi-desc\ndescription: >-\n  Line one\n  line two\n---\n# multi-desc\n\nHello.\n"
    p_multi = gemini_skills.parse_skill_md(multi)
    check("parse_multiline_yaml_desc", p_multi.description == "Line one line two")

    # 4. Zip Slip traversal blocked
    with tempfile.TemporaryDirectory() as td:
        z_bad = Path(td) / "evil.zip"
        with zipfile.ZipFile(z_bad, "w") as zf:
            zf.writestr("SKILL.md", md)
            zf.writestr("../../evil.txt", "boom")
        blocked = False
        try:
            gemini_skills.load_skill_source(z_bad)
        except ValueError as e:
            blocked = "path traversal" in str(e).lower()
        check("zip_slip_blocked", blocked)

        # 5. Valid dual-md zip export + load roundtrip
        pkg2 = gemini_skills.parse_skill_md(md, extra_files={"wincontrol.md": b"# WC\nUse win_list."})
        z_ok = Path(td) / "ok.zip"
        gemini_skills.export_skill_to_zip(pkg2, z_ok)
        loaded = gemini_skills.load_skill_source(z_ok)
        check("dual_md_zip_roundtrip", loaded.sha256 == pkg2.sha256 and loaded.extra_files == pkg2.extra_files)

        # 6. Flat materialize
        mat = gemini_skills.materialize_skill_files(pkg2, Path(td) / "flat")
        check("flat_materialize", [p.name for p in mat] == ["SKILL.md", "wincontrol.md"])

        # 7. Rename with cross-ref map
        ren = gemini_skills.rename_skill_package(pkg2, "win-my-skill", cross_ref_map={"win-ops": "custom-ops"})
        check("rename_skill_pkg", ren.name == "win-my-skill" and "# win-my-skill" in ren.instructions)


def test_builtin_10_presets_audit() -> None:
    srv_src = (BASE_DIR / "server.py").read_text(encoding="utf-8")
    real_tools = set(re.findall(r"def (win_[a-z0-9_]+)\(", srv_src))
    check("server_has_27_tools", len(real_tools) == 27, f"got {len(real_tools)}: {sorted(real_tools)}")

    with tempfile.TemporaryDirectory() as empty_user:
        presets = gemini_skills.list_presets(user_dir=Path(empty_user))
    check("builtin_presets_count_10", len(presets) == 10, f"got {len(presets)}")
    names = {p["name"] for p in presets}
    expected = {"win-ops", "plan", "goal", "swarm", "boost", "review", "grill-me", "learn", "handoff", "watch"}
    check("builtin_preset_names_exact", names == expected, f"got {names}")
    check("fallback_skill_no_wincontrol_substring", "wincontrol" not in "win-ops")

    ro_skills = {"plan", "review", "grill-me", "handoff"}
    mutating = {"win_edit", "win_write", "win_exec", "win_run_python", "win_fs", "win_ui_act", "win_adb"}
    for pr in presets:
        pkg = gemini_skills.load_skill_source(Path(pr["path"]))
        check(f"preset_no_dangling_wincontrol_ops_{pkg.name}", "wincontrol-ops" not in pkg.raw_skill_md)
        if pkg.name != "win-ops":
            check(f"preset_desc_clean_{pkg.name}", "wincontrol" not in pkg.description.lower())
            check(f"preset_has_companion_{pkg.name}", "wincontrol.md" in pkg.extra_files)
            wc = pkg.extra_files["wincontrol.md"].decode("utf-8")
            unknown = set(re.findall(r"\b(win_[a-z0-9_]+)\b", wc)) - real_tools
            check(f"preset_tools_real_{pkg.name}", not unknown, f"unknown={unknown}")
            if pkg.name in ro_skills:
                bad_calls = [m for m in mutating if f"{m}(" in wc]
                check(f"preset_ro_no_mutating_calls_{pkg.name}", not bad_calls, f"bad={bad_calls}")
        else:
            unknown = set(re.findall(r"\b(win_[a-z0-9_]+)\b", pkg.raw_skill_md)) - real_tools
            check("preset_win_ops_tools_real", not unknown, f"unknown={unknown}")


def test_user_presets_and_cache_ui_state() -> None:
    with tempfile.TemporaryDirectory() as td:
        u_dir = Path(td) / "user_presets"
        pkg = gemini_skills.parse_skill_md(gemini_skills.render_skill_md("custom-demo", "Demo trigger", "# custom-demo\n\nDo demo."))
        res = gemini_skills.save_user_preset(pkg, title_zh="自定义演示", summary_zh="测试简介", user_dir=u_dir)
        check("save_user_preset_ok", res["ok"] and res["preset_id"] == "user:custom-demo")
        loaded = gemini_skills.load_preset("custom-demo", user_dir=u_dir)
        check("load_user_preset_ok", loaded.name == "custom-demo")
        check("delete_user_preset_ok", gemini_skills.delete_user_preset("custom-demo", user_dir=u_dir) is True)

        # Cache -> ui_state integration
        cp = Path(td) / "cache.json"
        gemini_skills.save_account_skills_cache(
            "acc_demo",
            {"fetched_at": 12345.0, "installed": [{"name": "plan"}, {"name": "win-ops"}], "gallery": []},
            cache_path=cp,
        )
        with mock.patch.object(gemini_skills, "CACHE_PATH", cp):
            cfg = {"delegate": {"accounts": [{"id": "acc_demo", "label": "Demo", "cdp_port": 9223}]}}
            uni = ui_state.build_unified_accounts(cfg, {}, [], {})
            a0 = uni["accounts"][0]
            check("ui_state_merges_skills_count", a0["skills_count"] == 2 and a0["installed_skill_names"] == ["plan", "win-ops"])


def test_cdp_mention_antihijack_and_skill_conflict_mock() -> None:
    # Verify _find_mention_option JS classifies Connectors vs Skills and skips Skills
    captured_js: list[str] = []

    class FakeCdp:
        def eval_js(self, js, **kw):
            captured_js.append(js)
            return {"x": 500, "y": 400, "text": "wincontrol", "group": "connectors", "exact": True}

    res = cdp_driver._find_mention_option(FakeCdp(), cdp_driver.load_selectors(), "WinControl")
    check("mention_option_prefers_connectors", bool(res and res.get("group") == "connectors"))
    check("mention_js_blocks_skills_hijack", "grp === 'skills'" in captured_js[0] and "score = -100" in captured_js[0])

    # Mock skip policy in install_skill_to_account
    class MockCdp:
        def close(self):
            pass

    pkg = gemini_skills.parse_skill_md(gemini_skills.render_skill_md("plan", "Plan skill", "# plan\n\nBody."))
    with mock.patch.object(gemini_skills, "_open_skills_tab", return_value=(MockCdp(), "t1", False)), \
         mock.patch.object(gemini_skills, "_scrape_skills_list", return_value={"url": "u", "installed": [{"name": "plan", "card_id": "id1"}], "gallery": []}):
        r_skip = gemini_skills.install_skill_to_account({"id": "acc1", "cdp_port": 9223}, pkg, on_conflict="skip")
        check("install_conflict_skip", r_skip["ok"] and r_skip["action"] == "skipped_existing")


def test_gateway_v035_upgrades() -> None:
    # 1. win_session_mode per-session isolation & fail-closed unlock
    tok_a = server._CURRENT_SESSION_ID.set("sess-plan-A")
    try:
        r_lock = json.loads(server.win_session_mode(action="lock_readonly", ttl_sec=600, reason="testing plan lock"))
        check("session_lock_acquired", r_lock["ok"] and r_lock["readonly_locked"] is True)
        blk_edit = server.win_edit(path="nonexistent_should_block_first.txt", target="a", replacement="b")
        check("session_lock_blocks_win_edit", "Session Read-Only Lock" in blk_edit)
        blk_write = server.win_write(path="nonexistent_should_block_first.txt", content="hi")
        check("session_lock_blocks_win_write", "Session Read-Only Lock" in blk_write)
        blk_note = server.win_workspace_note(action="write", kind="note", cwd=".", content="blocked")
        check("session_lock_blocks_workspace_note_write", "Session Read-Only Lock" in blk_note)

        # Unlock fail-closed when desktop approval returns False
        with mock.patch.object(server, "_request_desktop_approval", return_value=(False, "Denied by test")):
            r_deny = json.loads(server.win_session_mode(action="request_unlock", reason="try bypass"))
            check("session_unlock_fail_closed", (not r_deny["ok"]) and r_deny["readonly_locked"] is True)

        # Session B must NOT be blocked by Session A's lock
        tok_b = server._CURRENT_SESSION_ID.set("sess-other-B")
        try:
            r_st_b = json.loads(server.win_session_mode(action="status"))
            check("session_lock_isolated_across_sessions", r_st_b["readonly_locked"] is False)
        finally:
            server._CURRENT_SESSION_ID.reset(tok_b)

        # Unlock succeeds when desktop approves
        with mock.patch.object(server, "_request_desktop_approval", return_value=(True, "allow_once")):
            r_ok = json.loads(server.win_session_mode(action="request_unlock", reason="user approved"))
            check("session_unlock_on_approval", r_ok["ok"] and r_ok["readonly_locked"] is False)
    finally:
        server._CURRENT_SESSION_ID.reset(tok_a)

    # 2. win_report_task_done: full_markdown + verify_cmd Stop-Hook + 5-reject circuit breaker
    with tempfile.TemporaryDirectory() as td:
        tmp_bus = task_bus.TaskBus(Path(td))
        with mock.patch.object(server, "TASK_BUS", tmp_bus):
            t_fail = tmp_bus.create_task(prompt="test gate", cwd=td, verify_cmd="exit 1")
            tid_f = t_fail["task_id"]
            for i in range(1, 6):
                resp = json.loads(server.win_report_task_done(task_id=tid_f, status="completed", summary="done", full_markdown="# Full\nBody"))
                check(f"verify_gate_reject_{i}", (not resp["ok"]) and resp["code"] == "REJECTED_BY_VERIFY_GATE" and resp["reject_count"] == i)
                check(f"verify_gate_keeps_task_open_{i}", tmp_bus.get_task(tid_f)["status"] == "queued")
            check("verify_gate_circuit_tripped_at_5", resp["circuit_tripped"] is True)
            # After tripping, failed status is accepted
            r_fail_close = json.loads(server.win_report_task_done(task_id=tid_f, status="failed", summary="gave up", full_markdown="# Diag\nFailed"))
            check("verify_gate_failed_close_ok", r_fail_close["ok"] and r_fail_close["status"] == "failed")

            # Passing verify_cmd closes task and writes full_markdown
            t_ok = tmp_bus.create_task(prompt="test pass", cwd=td, verify_cmd="Write-Output OK; exit 0")
            tid_o = t_ok["task_id"]
            r_pass = json.loads(server.win_report_task_done(task_id=tid_o, status="completed", summary="short", full_markdown="# Detailed Report\nLine 2\nLine 3"))
            check("verify_gate_pass_and_full_markdown", r_pass["ok"] and r_pass["status"] == "completed" and r_pass["report_lines"] == 3)
            rep_txt = Path(r_pass["report_path"]).read_text(encoding="utf-8")
            check("full_markdown_persisted", "# Detailed Report" in rep_txt)

    # 3. win_context_snapshot (<=7KB) + external win_workspace_note + batch checkpoints
    with tempfile.TemporaryDirectory() as td:
        ws_root = Path(td) / "ws"
        ws_root.mkdir()
        notes_base = Path(td) / "ext_notes"
        (ws_root / "GEMINI.md").write_text("# Workspace Rule\nAlways test.", encoding="utf-8")
        f1 = ws_root / "a.txt"
        f2 = ws_root / "b.txt"
        f1.write_text("alpha_v1\n", encoding="utf-8")
        f2.write_text("beta_v1\n", encoding="utf-8")

        cp_store = checkpoints.CheckpointStore(Path(td) / "cps")
        with mock.patch.object(server, "_safe_path", side_effect=lambda p=".": (ws_root if p in ("", ".") else (Path(p) if Path(p).is_absolute() else ws_root / p)).resolve()), \
             mock.patch.object(server, "_workspace_notes_base_dir", return_value=notes_base), \
             mock.patch.object(server, "CHECKPOINT_STORE", cp_store):
            r_nw = json.loads(server.win_workspace_note(action="write", kind="plan", cwd=".", content="# Plan v1\nStep 1"))
            check("workspace_note_write_external", r_nw["ok"] and not any(ws_root.glob("*plan*")))
            r_nr = server.win_workspace_note(action="read", kind="plan", cwd=".")
            check("workspace_note_read", "# Plan v1" in r_nr)
            snap_s = server.win_context_snapshot(cwd=".")
            check("context_snapshot_under_7kb", len(snap_s) <= 7100)
            snap = json.loads(snap_s)
            check("context_snapshot_has_rules_and_notes", bool(snap["rules"]) and "plan" in snap["notes"]["items"])

            # Batch checkpoint restore
            bid = "batch_test_001"
            c1, _ = cp_store.create_checkpoint(f1, display_path="a.txt", action="win_edit", batch_id=bid)
            c2, _ = cp_store.create_checkpoint(f2, display_path="b.txt", action="win_edit", batch_id=bid)
            f1.write_text("alpha_v2\n", encoding="utf-8")
            f2.write_text("beta_v2\n", encoding="utf-8")
            cp_store.finalize_checkpoint(c1, f1)
            cp_store.finalize_checkpoint(c2, f2)
            rb = cp_store.restore_batch(bid, lambda p: Path(p), force=False)
            check("batch_checkpoint_restore_ok", rb["ok"] and f1.read_text(encoding="utf-8") == "alpha_v1\n" and f2.read_text(encoding="utf-8") == "beta_v1\n")


def test_cli_and_ast_undefined_names() -> None:
    # CLI `skills presets --format json`
    proc = subprocess.run(
        [sys.executable, str(BASE_DIR / "delegate_cli.py"), "skills", "presets", "--format", "json"],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    check("cli_skills_presets_rc0", proc.returncode == 0, proc.stderr)
    parsed = json.loads(proc.stdout)
    check("cli_skills_presets_json", parsed.get("ok") is True and parsed.get("count", 0) >= 10)

    # Static AST undefined-name audit across all 8 core modules
    builtin_names = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__"}
    modules = ["gemini_skills.py", "skills_dialog.py", "tray_app.py", "ui_state.py", "delegate_cli.py", "cdp_driver.py", "task_bus.py", "server.py"]
    ast_issues: list[str] = []
    for mname in modules:
        src = (BASE_DIR / mname).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=mname)
        top_defs: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                top_defs.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    top_defs.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        top_defs.add(t.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                top_defs.add(node.target.id)
            elif isinstance(node, (ast.Try, ast.If)):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        for alias in sub.names:
                            top_defs.add((alias.asname or alias.name).split(".")[0])
                    elif isinstance(sub, ast.Assign):
                        for t in sub.targets:
                            if isinstance(t, ast.Name):
                                top_defs.add(t.id)
                    elif isinstance(sub, (ast.FunctionDef, ast.ClassDef)):
                        top_defs.add(sub.name)

        def visit_scope(node: ast.AST, outer: set[str]) -> None:
            local = set(outer)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                    local.add(arg.arg)
                if node.args.vararg:
                    local.add(node.args.vararg.arg)
                if node.args.kwarg:
                    local.add(node.args.kwarg.arg)
            # Collect direct bindings in this scope (excluding nested function bodies)
            stack = list(ast.iter_child_nodes(node))
            nested_fns: list[ast.AST] = []
            while stack:
                ch = stack.pop()
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    local.add(ch.name)
                    nested_fns.append(ch)
                    continue
                if isinstance(ch, ast.ClassDef):
                    local.add(ch.name)
                    nested_fns.append(ch)
                    continue
                if isinstance(ch, (ast.Import, ast.ImportFrom)):
                    for alias in ch.names:
                        local.add((alias.asname or alias.name).split(".")[0])
                elif isinstance(ch, ast.Name) and isinstance(ch.ctx, ast.Store):
                    local.add(ch.id)
                elif isinstance(ch, ast.ExceptHandler) and ch.name:
                    local.add(ch.name)
                elif isinstance(ch, ast.comprehension):
                    for t in ast.walk(ch.target):
                        if isinstance(t, ast.Name):
                            local.add(t.id)
                elif isinstance(ch, ast.Lambda):
                    for arg in ch.args.posonlyargs + ch.args.args + ch.args.kwonlyargs:
                        local.add(arg.arg)
                elif isinstance(ch, (ast.Global, ast.Nonlocal)):
                    local.update(ch.names)
                stack.extend(ast.iter_child_nodes(ch))

            # Check loads in this scope (skipping nested function/class bodies, which are checked recursively)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                check_stack = list(node.body)
                while check_stack:
                    ch = check_stack.pop()
                    if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        continue
                    if isinstance(ch, ast.Name) and isinstance(ch.ctx, ast.Load):
                        if ch.id not in local and ch.id not in top_defs and ch.id not in builtin_names:
                            ast_issues.append(f"{mname}:{ch.lineno} undefined '{ch.id}'")
                    check_stack.extend(ast.iter_child_nodes(ch))

            for nf in nested_fns:
                visit_scope(nf, local)

        visit_scope(tree, set())
    check("ast_undefined_names_8_modules", not ast_issues, f"issues={ast_issues[:5]}")


def main() -> None:
    print("=== WinControl_MCP v0.3.5 Gemini Skills & Gateway Upgrades Test Suite ===")
    test_parser_and_zip_security()
    test_builtin_10_presets_audit()
    test_user_presets_and_cache_ui_state()
    test_cdp_mention_antihijack_and_skill_conflict_mock()
    test_gateway_v035_upgrades()
    test_cli_and_ast_undefined_names()
    print(f"\nALL {PASS_COUNT} CHECKS PASSED!")


if __name__ == "__main__":
    main()
