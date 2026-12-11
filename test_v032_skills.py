"""WinControl_MCP v0.3.2 Unified Cross-Client Skill, Migration & Ping Verification Tests."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import delegate_cli
import ui_state

ALLOWED_SKILL_KEYS = {"name", "description", "license", "allowed-tools", "metadata"}

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name}" + (f" -> {detail}" if detail else ""))


def _validate_skill_md_strict(skill_path: Path) -> tuple[bool, str]:
    """Mirror Codex .system/skill-creator/scripts/quick_validate.py rules."""
    raw_bytes = skill_path.read_bytes()
    if b"\r\n" in raw_bytes or b"\r" in raw_bytes:
        return False, "contains CR/CRLF newlines"
    text = raw_bytes.decode("utf-8")
    if not text.startswith("---\n"):
        return False, "missing YAML frontmatter start"
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return False, "invalid YAML frontmatter block"
    fm = m.group(1)

    top_keys: set[str] = set()
    name_val = ""
    desc_lines: list[str] = []
    in_desc = False
    for line in fm.splitlines():
        if not line.startswith(" ") and ":" in line:
            in_desc = False
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            top_keys.add(k)
            if k == "name":
                name_val = v.strip("\"'")
            elif k == "description":
                if v in (">", ">-", "|", "|-"):
                    in_desc = True
                else:
                    desc_lines.append(v.strip("\"'"))
        elif in_desc and line.startswith("  "):
            desc_lines.append(line.strip())

    unexpected = top_keys - ALLOWED_SKILL_KEYS
    if unexpected:
        return False, f"unexpected top-level keys: {unexpected}"
    if not re.match(r"^[a-z0-9-]+$", name_val) or len(name_val) > 64:
        return False, f"invalid name: {name_val}"
    desc = " ".join(desc_lines).strip()
    if not desc or len(desc) > 1024 or "<" in desc or ">" in desc:
        return False, f"invalid description (len={len(desc)})"
    return True, "ok"


def main() -> int:
    print("=== WinControl_MCP v0.3.2 Unified Skill & Verification Test Suite ===")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        fake_home = tmp / "fake_home"
        fake_home.mkdir()
        custom_codex = tmp / "custom_codex_home"
        custom_codex.mkdir()

        orig_home = Path.home
        orig_cfg = delegate_cli.CONFIG_PATH
        orig_verify = delegate_cli.HOST_VERIFY_PATH
        orig_codex_env = os.environ.get("CODEX_HOME")

        fake_cfg = tmp / "config.json"
        fake_cfg.write_text(
            json.dumps({
                "bind_host": "127.0.0.1",
                "bind_port": 8767,
                "allowed_roots": [],
                "delegate": {"enabled": True, "connected_hosts": []},
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        Path.home = classmethod(lambda cls: fake_home)  # type: ignore[method-assign]
        delegate_cli.CONFIG_PATH = fake_cfg
        delegate_cli.HOST_VERIFY_PATH = tmp / "host_verify.json"
        os.environ["CODEX_HOME"] = str(custom_codex)

        try:
            # 1. CODEX_HOME respected + strict quick_validate schema on all 3 global skills
            for ag in ("antigravity", "codex", "claude"):
                rc = delegate_cli.main(["install-rule", "--agent", ag, "--scope", "global", "--format", "json"])
                gt = delegate_cli.global_rule_target(ag)
                check(f"global_install_{ag}", rc == 0 and gt is not None and gt[1].is_file())
                ok_s, reason = _validate_skill_md_strict(gt[1])
                check(f"quick_validate_schema_{ag}", ok_s, reason)
                txt = gt[1].read_text(encoding="utf-8")
                check(f"anti_bypass_rule_{ag}", "import server" in txt and "ping --host-agent" in txt)

            codex_gt = delegate_cli.global_rule_target("codex")
            check("codex_home_env_respected", codex_gt is not None and str(codex_gt[0]).startswith(str(custom_codex)))
            yaml_path = codex_gt[0] / "agents" / "openai.yaml"
            yaml_txt = yaml_path.read_text(encoding="utf-8")
            m_sd = re.search(r'short_description:\s*"([^"]+)"', yaml_txt)
            check(
                "codex_openai_yaml_valid",
                yaml_path.is_file()
                and 'display_name:' in yaml_txt
                and "$wincontrol" in yaml_txt
                and "allow_implicit_invocation: true" in yaml_txt
                and m_sd is not None
                and 25 <= len(m_sd.group(1)) <= 64,
                f"short_desc_len={len(m_sd.group(1)) if m_sd else 0}",
            )
            check("never_touches_global_gemini_md", not (fake_home / ".gemini" / "GEMINI.md").exists())

            # 2. Legacy migration: old AGENTS.md marker block + old wincontrol-delegate skill + ghost connected_hosts
            old_agents = custom_codex / "AGENTS.md"
            old_agents.write_text(
                "# My Global Codex Rules\nKeep this user rule.\n\n"
                "<!-- WINCONTROL-DELEGATE:START -->\n## WinControl v0.3.0 old\n<!-- WINCONTROL-DELEGATE:END -->\n",
                encoding="utf-8",
            )
            old_agy_dir = fake_home / ".gemini" / "config" / "skills" / "wincontrol-delegate"
            old_agy_dir.mkdir(parents=True, exist_ok=True)
            (old_agy_dir / "SKILL.md").write_text("---\nname: wincontrol-delegate\n---\nold wincontrol delegate\n", encoding="utf-8")
            cfg_obj = delegate_cli.load_config()
            cfg_obj["delegate"]["connected_hosts"].append({
                "agent": "codex",
                "scope": "global",
                "target_dir": str(custom_codex),
                "rule_path": str(old_agents),
                "installed_at": 1.0,
            })
            delegate_cli._save_config_atomic(cfg_obj)

            hosts_before = delegate_cli.scan_connected_hosts(delegate_cli.load_config())
            sum_before = ui_state.summarize_local_agents(hosts_before)
            check(
                "detects_legacy_rule_needs_attention",
                sum_before["global_rows"]["codex"]["status_level"] == "needs_attention"
                and sum_before["global_rows"]["antigravity"]["status_level"] == "needs_attention",
            )

            delegate_cli.main(["install-rule", "--agent", "codex", "--scope", "global", "--format", "json"])
            delegate_cli.main(["install-rule", "--agent", "antigravity", "--scope", "global", "--format", "json"])
            agents_after = old_agents.read_text(encoding="utf-8")
            check(
                "legacy_migration_cleans_markers_keeps_user_text",
                "Keep this user rule." in agents_after and "WINCONTROL-DELEGATE:START" not in agents_after,
            )
            check("legacy_old_skill_dir_cleaned", not old_agy_dir.exists())
            cfg_after = delegate_cli.load_config()
            codex_globals = [
                h for h in cfg_after["delegate"]["connected_hosts"]
                if h.get("agent") == "codex" and h.get("scope") == "global"
            ]
            check("no_ghost_global_entries", len(codex_globals) == 1, f"count={len(codex_globals)}")

            # 3. Verification state machine: installed_unverified -> verified via record_host_verification
            hosts_mid = delegate_cli.scan_connected_hosts(delegate_cli.load_config())
            sum_mid = ui_state.summarize_local_agents(hosts_mid, now=1000.0)
            check(
                "state_installed_unverified_before_ping",
                sum_mid["global_rows"]["antigravity"]["status_level"] == "installed_unverified"
                and sum_mid["global_rows"]["antigravity"]["trigger_syntax"] == "/wincontrol"
                and sum_mid["global_rows"]["codex"]["trigger_syntax"] == "$wincontrol",
            )

            delegate_cli.record_host_verification("antigravity", source="ping", gateway_online=True, delegate_enabled=True, ready_accounts=1)
            hosts_ver = delegate_cli.scan_connected_hosts(delegate_cli.load_config())
            sum_ver = ui_state.summarize_local_agents(hosts_ver)
            check(
                "state_verified_after_ping",
                sum_ver["global_rows"]["antigravity"]["status_level"] == "verified"
                and "刚刚" in sum_ver["global_rows"]["antigravity"]["status_text"]
                and sum_ver["total_verified"] == 1,
            )

            # 4. Broken CLI path detection -> needs_attention
            agy_md = delegate_cli.global_rule_target("antigravity")[1]
            broken_txt = agy_md.read_text(encoding="utf-8").replace("wincontrol.bat", "missing_dir_xyz\\wincontrol.bat")
            delegate_cli._write_text_atomic_lf(agy_md, broken_txt)
            hosts_broken = delegate_cli.scan_connected_hosts(delegate_cli.load_config())
            sum_broken = ui_state.summarize_local_agents(hosts_broken)
            check(
                "broken_cli_path_detected",
                sum_broken["global_rows"]["antigravity"]["cli_path_valid"] is False
                and sum_broken["global_rows"]["antigravity"]["status_level"] == "needs_attention",
            )

            # 5. Non-managed user SKILL.md must NEVER be deleted by remove_host_rule
            claude_md = delegate_cli.global_rule_target("claude")[1]
            delegate_cli._write_text_atomic_lf(claude_md, "---\nname: custom\ndescription: user own skill\n---\n# Keep me\n")
            delegate_cli.remove_host_rule("claude", claude_md.parent, scope="global")
            check("never_deletes_unmanaged_user_skill", claude_md.is_file() and "# Keep me" in claude_md.read_text(encoding="utf-8"))

            # 6. Clean rollback for managed antigravity & codex skills
            delegate_cli.main(["install-rule", "--agent", "antigravity", "--scope", "global", "--format", "json"])
            delegate_cli.remove_host_rule("antigravity", agy_md.parent, scope="global")
            delegate_cli.remove_host_rule("codex", codex_gt[0], scope="global")
            check("clean_rollback_managed_skills", (not agy_md.exists()) and (not codex_gt[0].exists()))
        finally:
            Path.home = orig_home  # type: ignore[method-assign]
            delegate_cli.CONFIG_PATH = orig_cfg
            delegate_cli.HOST_VERIFY_PATH = orig_verify
            if orig_codex_env is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = orig_codex_env

    print(f"\nResult: {passed}/{passed + failed} passed, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
