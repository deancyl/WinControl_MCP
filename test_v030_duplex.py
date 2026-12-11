"""WinControl_MCP v0.3.0 — Comprehensive Duplex Engine Test Suite."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import bundle_fallback
import cdp_driver
import checkpoints
import delegate_cli
import redaction
import task_bus
import worktree_iso

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(cond), detail))
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {name}" + (f" -- {detail}" if detail else ""))


def test_redaction() -> None:
    red = redaction.SecretRedactor(
        enabled=True,
        literal_secrets=["MY_SUPER_GATEWAY_TOKEN_123456"],
        allow_paths=["allowed/.env.example"],
    )
    ok_env, _ = red.check_file_access(Path("project/.env"))
    ok_key, _ = red.check_file_access(Path("project/id_rsa"))
    ok_ex, _ = red.check_file_access(Path("allowed/.env.example"))
    check("redaction_sensitive_files", (not ok_env) and (not ok_key) and ok_ex)

    sample = (
        "line1\n"
        "Authorization: Bearer MY_SUPER_GATEWAY_TOKEN_123456\n"
        "ghp_1234567890abcdefghij1234567890abcd\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAtmp\n"
        "-----END RSA PRIVATE KEY-----\n"
        "line7"
    )
    out, cnt = red.redact_text(sample)
    check(
        "redaction_preserves_lines_and_scrubs",
        cnt >= 3
        and "MY_SUPER_GATEWAY_TOKEN_123456" not in out
        and "ghp_1234567890" not in out
        and "MIIEowIBAAKCAQEAtmp" not in out
        and len(out.splitlines()) == len(sample.splitlines()),
        f"cnt={cnt}, lines={len(out.splitlines())}/{len(sample.splitlines())}",
    )
    check(
        "redaction_writeback_guard",
        redaction.contains_redacted_placeholder("token = [REDACTED_SECRET]")
        and redaction.has_new_redacted_placeholder("a=1", "a=[REDACTED_SECRET]")
        and not redaction.has_new_redacted_placeholder("a=[REDACTED_SECRET]", "a=[REDACTED_SECRET]"),
    )


def test_task_bus_and_write_fence() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bus = task_bus.TaskBus(tmp / ".runtime")
        t = bus.create_task(
            prompt="Analyze repo with secret ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            cwd=str(tmp),
            host_agent="antigravity",
            allow_write=["src/**"],
            forbid_write=["src/secret.py"],
        )
        tid = t["task_id"]
        check("task_bus_prompt_redacted", "ghp_abcdefgh" not in t["prompt"] and t["redacted_secrets"] >= 1)

        # Write fence tests (Windows case-insensitive, * does not cross /)
        ok1, _ = task_bus.check_write_fence(tmp / "src" / "app.py", tmp, ["src/**"], ["src/secret.py"])
        ok2, _ = task_bus.check_write_fence(tmp / "src" / "secret.py", tmp, ["src/**"], ["src/secret.py"])
        ok3, _ = task_bus.check_write_fence(tmp / "README.md", tmp, ["src/**"], ["src/secret.py"])
        ok4, _ = task_bus.check_write_fence(tmp / "src" / "sub" / "a.py", tmp, ["src/*.py"], [])
        check("task_bus_write_fence", ok1 and (not ok2) and (not ok3) and (not ok4))

        # Explicit downgrade + compact report <= 3072 bytes
        bus.mark_downgraded(tid, "devmode_unavailable")
        claimed = bus.claim_pending_task(tid)
        check("task_bus_claim", claimed is not None and claimed["status"] == "running")

        bus.set_awaiting_human(tid, kind="approval", message="Allow card", grace_sec=60)
        evs = bus.get_active_human_events()
        check("task_bus_human_events", len(evs) == 1 and evs[0]["task_id"] == tid)
        bus.clear_awaiting_human(tid)

        done = bus.report_task_done(tid, status="completed", summary="X" * 5000, files_changed=["src/app.py"])
        rep = bus.build_compact_report(done)
        rep_bytes = len(json.dumps(rep, ensure_ascii=False).encode("utf-8"))
        check(
            "task_bus_compact_report_and_downgrade",
            rep["ok"]
            and rep["downgraded"] is True
            and rep["downgrade_reason"] == "devmode_unavailable"
            and bool(rep.get("fix_hint"))
            and rep_bytes <= 3072
            and Path(rep["report_path"]).is_file(),
            f"bytes={rep_bytes}",
        )

        bus.set_cooldown("account:main_u7", 120)
        check("task_bus_cooldown", bus.get_cooldown_remaining("account:main_u7") > 100)


def test_worktree_isolation() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        wt_base = tmp / "worktrees"
        reports = tmp / "reports"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        (repo / "hello.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )

        # Success path: commit in isolated worktree, main repo stays clean
        iso = worktree_iso.create_isolated_worktree(repo, "dl_ok_1", base_dir=wt_base)
        (iso.worktree_path / "hello.txt").write_text("v2\n", encoding="utf-8")
        fin = worktree_iso.finalize_worktree(iso, task_id="dl_ok_1", reports_dir=reports)
        st_main = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True).stdout.strip()
        check(
            "worktree_isolate_commit",
            fin["has_changes"]
            and bool(fin["commit_sha"])
            and fin["cherry_pick_cmd"].startswith("git cherry-pick ")
            and st_main == ""
            and not iso.worktree_path.exists(),
            f"sha={fin['commit_sha']}",
        )

        # Failure path: abort preserves .patch and cleans worktree
        iso2 = worktree_iso.create_isolated_worktree(repo, "dl_fail_2", base_dir=wt_base)
        (iso2.worktree_path / "hello.txt").write_text("broken\n", encoding="utf-8")
        patch_path = worktree_iso.abort_and_preserve_patch(iso2, "dl_fail_2", reports)
        check(
            "worktree_abort_preserves_patch",
            bool(patch_path) and Path(patch_path).is_file() and "broken" in Path(patch_path).read_text(encoding="utf-8") and not iso2.worktree_path.exists(),
        )


def test_bundle_fallback() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "app.py").write_text("x = 1\n", encoding="utf-8")
        (tmp / ".env").write_text("SECRET=12345678901234567890\n", encoding="utf-8")
        red = redaction.SecretRedactor(enabled=True)
        bp, n_inc, _ = bundle_fallback.build_sanitized_context_bundle(
            cwd=tmp, task_id="t1", context_files=["app.py", ".env"], redactor=red, out_dir=tmp / "bundles"
        )
        btxt = bp.read_text(encoding="utf-8")
        check("bundle_skips_sensitive", n_inc == 1 and "12345678901234567890" not in btxt and "x = 1" in btxt)

        cp_store = checkpoints.CheckpointStore(tmp / ".checkpoints")
        # Blocked by [REDACTED placeholder
        bad_res = bundle_fallback.apply_bundle_changes_safely(
            file_blocks=[("app.py", "token = '[REDACTED_SECRET]'\n")],
            cwd=tmp,
            checkpoint_store=cp_store,
        )
        check("bundle_blocks_redacted_writeback", not bad_res["ok"] and "REDACTED_PLACEHOLDER_WRITEBACK" in bad_res["error"])

        # Verify fails -> automatic rollback restores original content
        rb_res = bundle_fallback.apply_bundle_changes_safely(
            file_blocks=[("app.py", "x = 999\n")],
            cwd=tmp,
            checkpoint_store=cp_store,
            verify_cmd=f'"{sys.executable}" -c "import sys; sys.exit(1)"',
        )
        check(
            "bundle_verify_fail_rollback",
            (not rb_res["ok"]) and rb_res.get("rolled_back") is True and (tmp / "app.py").read_text(encoding="utf-8") == "x = 1\n",
        )


def test_routing_and_install_rule() -> None:
    cfg = {
        "public_url": "https://thinkbook.299868.xyz",
        "delegate": {
            "accounts": [
                {"id": "main_u7", "label": "u/7", "browser_mode": "attach_existing", "cdp_port": 9222, "authuser": 7, "devmode_enabled": True, "app_mention": "WinControl"},
                {"id": "pool_2", "label": "普通号", "browser_mode": "managed_profile", "cdp_port": 9223, "authuser": 0, "devmode_enabled": False, "app_mention": ""},
            ]
        },
    }
    acc1, mode1, r1, _ = delegate_cli.select_account_and_mode(cfg, requested_mode="auto", requested_account="auto", cooldowns={}, tunnel_online=True)
    check("route_mcp_ready", acc1 is not None and acc1["id"] == "main_u7" and mode1 == "mcp_duplex" and r1 == "")

    # Tunnel offline -> explicit downgrade
    _, mode2, r2, _ = delegate_cli.select_account_and_mode(cfg, requested_mode="auto", requested_account="auto", cooldowns={}, tunnel_online=False)
    check("route_tunnel_offline_downgrade", mode2 == "bundle_fallback" and r2 == "tunnel_offline")

    # Forced --mode mcp when tunnel offline -> blocked_mcp
    _, mode3, r3, _ = delegate_cli.select_account_and_mode(cfg, requested_mode="mcp", requested_account="auto", cooldowns={}, tunnel_online=False)
    check("route_forced_mcp_refuses_downgrade", mode3 == "blocked_mcp" and r3 == "tunnel_offline")

    # Main account rate-limited -> fallback to pool_2 with explicit reason
    acc4, mode4, r4, _ = delegate_cli.select_account_and_mode(
        cfg,
        requested_mode="auto",
        requested_account="auto",
        cooldowns={"account:main_u7": {"remaining_sec": 180}},
        tunnel_online=True,
    )
    check("route_rate_limit_fallback", acc4 is not None and acc4["id"] == "pool_2" and mode4 == "bundle_fallback" and r4 == "account_rate_limited_fallback")

    # DevMode URL helper for /u/7
    check("devmode_u7_url", cdp_driver.gemini_devmode_url(7) == "https://gemini.google.com/u/7/devmode")

    # install-rule for Antigravity & Codex (including idempotency) — isolated from real config.json
    with tempfile.TemporaryDirectory() as td:
        orig_cfg_path = delegate_cli.CONFIG_PATH
        delegate_cli.CONFIG_PATH = Path(td) / "test_config.json"
        delegate_cli.CONFIG_PATH.write_text("{}", encoding="utf-8")
        try:
            rc_a = delegate_cli.main(["install-rule", "--agent", "antigravity", "--target", td, "--format", "json"])
            rc_c1 = delegate_cli.main(["install-rule", "--agent", "codex", "--target", td, "--format", "json"])
            rc_c2 = delegate_cli.main(["install-rule", "--agent", "codex", "--target", td, "--format", "json"])
            ag_file = Path(td) / ".agent" / "rules" / "wincontrol-delegate.md"
            cx_file = Path(td) / "AGENTS.md"
            cx_txt = cx_file.read_text(encoding="utf-8") if cx_file.is_file() else ""
            check(
                "install_rule_antigravity_and_codex",
                rc_a == 0
                and rc_c1 == 0
                and rc_c2 == 0
                and ag_file.is_file()
                and cx_file.is_file()
                and cx_txt.count("<!-- WINCONTROL-DELEGATE:START -->") == 1,
            )
        finally:
            delegate_cli.CONFIG_PATH = orig_cfg_path


def test_mock_cdp_websocket() -> None:
    """Spin up a minimal RFC6455 loopback server to verify MiniWSClient & nonce extraction."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    nonce = "abc1234567"
    s_tag, e_tag = cdp_driver.result_delimiters(nonce)
    probe_state = {"calls": 0}

    def _ws_send(conn: socket.socket, text: str) -> None:
        data = text.encode("utf-8")
        hdr = bytearray([0x81])
        if len(data) < 126:
            hdr.append(len(data))
        elif len(data) < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", len(data)))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", len(data)))
        conn.sendall(bytes(hdr) + data)

    def _ws_recv(conn: socket.socket) -> str:
        def _exact(n: int) -> bytes:
            b = bytearray()
            while len(b) < n:
                ch = conn.recv(n - len(b))
                if not ch:
                    raise EOFError
                b.extend(ch)
            return bytes(b)
        _, b2 = _exact(2)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4)
        payload = _exact(length)
        return bytes(b ^ mask[i & 3] for i, b in enumerate(payload)).decode("utf-8")

    def _serve() -> None:
        conn, _ = srv.accept()
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = ""
            for line in req.decode("latin-1").splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode()
            )
            while True:
                msg = json.loads(_ws_recv(conn))
                rid = msg["id"]
                method = msg["method"]
                if method == "Runtime.evaluate":
                    expr = msg.get("params", {}).get("expression", "")
                    if "activeApprovalCard" in expr:
                        probe_state["calls"] += 1
                        c = probe_state["calls"]
                        if c <= 2:
                            val = {"readyState": "interactive", "url": "https://gemini.google.com/u/7/app", "needsLogin": False, "hasCaptcha": False, "hasInput": True, "hasSendBtn": True, "isGenerating": False, "activeApprovalCard": False, "rateLimited": False, "responseCount": 0, "lastReply": ""}
                        elif c == 3:
                            val = {"readyState": "complete", "url": "https://gemini.google.com/u/7/app", "needsLogin": False, "hasCaptcha": False, "hasInput": True, "hasSendBtn": True, "isGenerating": True, "activeApprovalCard": True, "rateLimited": False, "responseCount": 0, "lastReply": ""}
                        else:
                            val = {"readyState": "complete", "url": "https://gemini.google.com/u/7/app", "needsLogin": False, "hasCaptcha": False, "hasInput": True, "hasSendBtn": True, "isGenerating": False, "activeApprovalCard": False, "rateLimited": False, "responseCount": 1, "lastReply": f"done\n{s_tag}\nMOCK_OK_SUMMARY\n{e_tag}"}
                        _ws_send(conn, json.dumps({"id": rid, "result": {"result": {"value": val}}}))
                    elif "rich-textarea" in expr or "send-button" in expr:
                        _ws_send(conn, json.dumps({"id": rid, "result": {"result": {"value": {"x": 100, "y": 100}}}}))
                    else:
                        _ws_send(conn, json.dumps({"id": rid, "result": {"result": {"value": {"ok": False}}}}))
                else:
                    _ws_send(conn, json.dumps({"id": rid, "result": {}}))
        except Exception:
            pass
        finally:
            conn.close()
            srv.close()

    th = threading.Thread(target=_serve, daemon=True)
    th.start()

    human_events: list[str] = []
    resolved_flag: list[bool] = []
    turn = cdp_driver.run_gemini_web_turn(
        ws_url=f"ws://127.0.0.1:{port}/devtools/page/mock",
        prompt="hello",
        nonce=nonce,
        timeout_sec=15.0,
        human_grace_sec=10.0,
        on_awaiting_human=lambda k, m, u: human_events.append(k),
        on_human_resolved=lambda: resolved_flag.append(True),
    )
    check(
        "mock_cdp_approval_grace_and_nonce",
        turn["status"] == "completed"
        and turn["reply"] == "MOCK_OK_SUMMARY"
        and human_events == ["approval"]
        and resolved_flag == [True],
        f"turn={turn}, human={human_events}",
    )


def test_audit_hardening() -> None:
    # 1. Fast CDP unreachable check (< 0.8s on unopened port)
    t0 = time.monotonic()
    ok_cdp, _ = cdp_driver.is_cdp_reachable(59991, timeout=0.6)
    dt = time.monotonic() - t0
    check("audit_fast_cdp_unreachable", (not ok_cdp) and dt < 0.8, f"dt={dt:.3f}s")

    # 2. TaskBus fast worktree paths + last_verified_success
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bus = task_bus.TaskBus(tmp / ".runtime")
        t = bus.create_task(prompt="demo", cwd=str(tmp), host_agent="antigravity")
        bus.update_task(t["task_id"], worktree_path=str(tmp / "wt1"), status="running")
        check("audit_fast_worktree_paths", bus.get_active_worktree_paths() == [str(tmp / "wt1")])
        bus.report_task_done(t["task_id"], status="completed", summary="ok")
        lv = bus.get_last_verified_success()
        check("audit_last_verified_success", lv is not None and lv["task_id"] == t["task_id"])

    # 3. Connected hosts scan + safe uninstall preserving unrelated AGENTS.md text (isolated config)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        orig_cfg_path = delegate_cli.CONFIG_PATH
        delegate_cli.CONFIG_PATH = tmp / "test_config.json"
        delegate_cli.CONFIG_PATH.write_text("{}", encoding="utf-8")
        try:
            agents_md = tmp / "AGENTS.md"
            agents_md.write_text("# My Custom Project Rules\nKeep this line.\n", encoding="utf-8")
            delegate_cli.main(["install-rule", "--agent", "codex", "--target", str(tmp), "--format", "json"])
            found = delegate_cli.scan_connected_hosts({"allowed_roots": [str(tmp)], "delegate": {}})
            check("audit_connected_hosts_autodiscover", any(h["agent"] == "codex" and h["valid"] for h in found))
            delegate_cli.remove_host_rule("codex", tmp)
            remain = agents_md.read_text(encoding="utf-8")
            check(
                "audit_uninstall_preserves_user_agents_md",
                "Keep this line." in remain and "WINCONTROL-DELEGATE:START" not in remain,
            )

            # Global scope install + clean rollback (Antigravity Skill + Codex global AGENTS.md)
            fake_home = tmp / "fake_home"
            fake_home.mkdir()
            orig_home = Path.home
            Path.home = classmethod(lambda cls: fake_home)  # type: ignore[method-assign]
            try:
                codex_dir = fake_home / ".codex"
                codex_dir.mkdir(parents=True, exist_ok=True)
                (codex_dir / "AGENTS.md").write_text("# Global Codex Rules\nDo not delete me.\n", encoding="utf-8")

                rc_g1 = delegate_cli.main(["install-rule", "--agent", "antigravity", "--scope", "global", "--format", "json"])
                rc_g2 = delegate_cli.main(["install-rule", "--agent", "codex", "--scope", "global", "--format", "json"])
                agy_skill = fake_home / ".gemini" / "config" / "skills" / "wincontrol" / "SKILL.md"
                codex_skill = fake_home / ".codex" / "skills" / "wincontrol" / "SKILL.md"
                codex_yaml = fake_home / ".codex" / "skills" / "wincontrol" / "agents" / "openai.yaml"
                check(
                    "audit_global_install_ok",
                    rc_g1 == 0 and rc_g2 == 0 and agy_skill.is_file() and codex_skill.is_file() and codex_yaml.is_file(),
                )
                check("audit_global_never_touches_gemini_md", not (fake_home / ".gemini" / "GEMINI.md").exists())

                found_g = delegate_cli.scan_connected_hosts({"allowed_roots": [], "delegate": {}})
                check(
                    "audit_global_autodiscover",
                    any(h["agent"] == "antigravity" and h.get("scope") == "global" and h["valid"] for h in found_g)
                    and any(h["agent"] == "codex" and h.get("scope") == "global" and h["valid"] for h in found_g),
                )

                delegate_cli.remove_host_rule("antigravity", agy_skill.parent, scope="global")
                delegate_cli.remove_host_rule("codex", codex_skill.parent, scope="global")
                codex_after = (codex_dir / "AGENTS.md").read_text(encoding="utf-8")
                check(
                    "audit_global_clean_rollback",
                    (not agy_skill.exists())
                    and (not agy_skill.parent.exists())
                    and (not codex_skill.exists())
                    and (not codex_skill.parent.exists())
                    and ("Do not delete me." in codex_after)
                    and ("WINCONTROL-DELEGATE:START" not in codex_after),
                )

                # Edge case 1: Project dir with its own SKILL.md must NEVER be overwritten by project-scope Antigravity install
                skill_repo = tmp / "my_skill_repo"
                skill_repo.mkdir()
                user_skill = skill_repo / "SKILL.md"
                user_skill.write_text("# User Own Skill\nNever touch this.\n", encoding="utf-8")
                rc_proj = delegate_cli.main(["install-rule", "--agent", "antigravity", "--scope", "project", "--target", str(skill_repo), "--format", "json"])
                proj_rule = skill_repo / ".agent" / "rules" / "wincontrol-delegate.md"
                check(
                    "audit_project_never_overwrites_user_skill_md",
                    rc_proj == 0 and proj_rule.is_file() and user_skill.read_text(encoding="utf-8") == "# User Own Skill\nNever touch this.\n",
                )
                delegate_cli.remove_host_rule("antigravity", skill_repo, scope="project")
                check(
                    "audit_project_remove_keeps_user_skill_md",
                    (not proj_rule.exists()) and user_skill.read_text(encoding="utf-8") == "# User Own Skill\nNever touch this.\n",
                )

                # Edge case 2: Reversed markers in AGENTS.md must not corrupt user text on remove
                bad_dir = tmp / "bad_markers_repo"
                bad_dir.mkdir()
                bad_agents = bad_dir / "AGENTS.md"
                bad_content = "<!-- WINCONTROL-DELEGATE:END -->\nIMPORTANT_USER_RULE\n<!-- WINCONTROL-DELEGATE:START -->\n"
                bad_agents.write_text(bad_content, encoding="utf-8")
                delegate_cli.remove_host_rule("codex", bad_dir, scope="project")
                check(
                    "audit_reversed_markers_no_corruption",
                    "IMPORTANT_USER_RULE" in bad_agents.read_text(encoding="utf-8"),
                )
            finally:
                Path.home = orig_home  # type: ignore[method-assign]
        finally:
            delegate_cli.CONFIG_PATH = orig_cfg_path

    # 4. local_mcp_bridge loads cleanly with 3 lightweight tools
    import local_mcp_bridge
    tool_names = {t.name for t in local_mcp_bridge.mcp._tool_manager.list_tools()}
    check(
        "audit_local_mcp_bridge_tools",
        tool_names == {"wincontrol_delegate_start", "wincontrol_delegate_wait", "wincontrol_delegate_status"},
        f"tools={sorted(tool_names)}",
    )


def main() -> int:
    test_redaction()
    test_task_bus_and_write_fence()
    test_worktree_isolation()
    test_bundle_fallback()
    test_routing_and_install_rule()
    test_mock_cdp_websocket()
    test_audit_hardening()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\nSummary: {passed}/{total} passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
