"""Focused tests for compliant TRAE (CN & International) native Skill integration."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import delegate_cli
import ui_state

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f" -> {detail}" if detail else ""))


def main() -> int:
    orig_home = Path.home
    orig_trae_env = os.environ.get("TRAE_HOME")
    orig_cfg_path = delegate_cli.CONFIG_PATH
    orig_verify_path = delegate_cli.HOST_VERIFY_PATH

    try:
        with tempfile.TemporaryDirectory(prefix="wc_trae_test_") as td:
            root = Path(td)
            fake_home = root / "home"
            fake_home.mkdir()
            (fake_home / ".trae-cn").mkdir()
            proj_dir = root / "sample_repo"
            proj_dir.mkdir()

            Path.home = classmethod(lambda cls: fake_home)  # type: ignore[assignment]
            os.environ.pop("TRAE_HOME", None)
            delegate_cli.CONFIG_PATH = root / "config.json"
            delegate_cli.HOST_VERIFY_PATH = root / "host_verify.json"
            delegate_cli.CONFIG_PATH.write_text('{"allowed_roots": [], "delegate": {"enabled": true}}\n', encoding="utf-8")

            # 1. Domestic .trae-cn auto-resolution
            check("trae_home_prefers_cn", delegate_cli._trae_home() == fake_home / ".trae-cn")
            check("trae_folder_name_cn", delegate_cli.trae_data_folder_name() == ".trae-cn")
            check("trae_detected_cn", delegate_cli.detect_host_installed("trae") is True)
            check("trae_trigger_syntax", delegate_cli.trigger_syntax_for_agent("trae") == "/wincontrol")

            # 2. Global native Skill install (compliant SKILL.md only, zero internal state mutation)
            rc_g = delegate_cli.main(["install-rule", "--agent", "trae", "--scope", "global", "--format", "json"])
            skill_g = fake_home / ".trae-cn" / "skills" / "wincontrol" / "SKILL.md"
            check("global_install_rc0", rc_g == 0)
            check("global_skill_exists", skill_g.is_file())
            txt_g = skill_g.read_text(encoding="utf-8") if skill_g.is_file() else ""
            check("global_skill_frontmatter", txt_g.startswith("---\nname: wincontrol\n"))
            check("global_skill_managed_tag", 'managed-by: "wincontrol-mcp"' in txt_g)
            check("global_skill_uses_cli", "wincontrol.bat" in txt_g and "--host-agent trae" in txt_g)
            check("global_skill_no_internal_files", not (fake_home / ".trae-cn" / "skill-config.json").exists())

            # 3. Auto-discovery & ui_state 4-row summary
            hosts = delegate_cli.scan_connected_hosts({"allowed_roots": [], "delegate": {}})
            trae_hosts = [h for h in hosts if h["agent"] == "trae" and h["scope"] == "global"]
            check("global_auto_discovered", len(trae_hosts) == 1 and trae_hosts[0]["valid"] is True)
            summary = ui_state.summarize_local_agents(hosts)
            check("ui_state_has_trae_row", "trae" in summary["global_rows"])
            check("ui_state_trae_installed_unverified", summary["global_rows"]["trae"]["status_level"] == "installed_unverified")

            # 4. Ping verification lights up verified badge
            delegate_cli.record_host_verification("trae", source="ping", gateway_online=True, delegate_enabled=True, ready_accounts=1)
            hosts_v = delegate_cli.scan_connected_hosts({"allowed_roots": [], "delegate": {}})
            sum_v = ui_state.summarize_local_agents(hosts_v)
            check("ui_state_trae_verified", sum_v["global_rows"]["trae"]["status_level"] == "verified")

            # 5. Clean global uninstall leaves no managed residue
            rc_ug = delegate_cli.main(["uninstall-rule", "--agent", "trae", "--scope", "global", "--format", "json"])
            check("global_uninstall_rc0", rc_ug == 0)
            check("global_skill_removed", not skill_g.exists() and not skill_g.parent.exists())

            # 6. Project-scoped native Skill (.trae/skills/wincontrol/SKILL.md)
            rc_p = delegate_cli.main([
                "install-rule", "--agent", "trae", "--scope", "project", "--target", str(proj_dir), "--format", "json"
            ])
            skill_p = proj_dir / ".trae" / "skills" / "wincontrol" / "SKILL.md"
            check("project_install_rc0", rc_p == 0)
            check("project_skill_exists", skill_p.is_file())
            hosts_p = delegate_cli.scan_connected_hosts({"allowed_roots": [str(proj_dir)], "delegate": {}})
            proj_trae = [h for h in hosts_p if h["agent"] == "trae" and h["scope"] == "project"]
            check("project_auto_discovered", len(proj_trae) == 1 and proj_trae[0]["valid"] is True)
            rc_up = delegate_cli.main([
                "uninstall-rule", "--agent", "trae", "--scope", "project", "--target", str(proj_dir), "--format", "json"
            ])
            check("project_uninstall_rc0", rc_up == 0)
            check("project_skill_removed", not skill_p.exists())

            # 7. International .trae fallback when .trae-cn is absent
            (fake_home / ".trae-cn" / "skills").rmdir()
            (fake_home / ".trae-cn").rmdir()
            (fake_home / ".trae").mkdir()
            check("trae_home_fallback_intl", delegate_cli._trae_home() == fake_home / ".trae")
            check("trae_folder_name_intl", delegate_cli.trae_data_folder_name() == ".trae")

            # 8. TRAE_HOME env override
            custom_home = root / "custom_trae"
            os.environ["TRAE_HOME"] = str(custom_home)
            check("trae_home_env_override", delegate_cli._trae_home() == custom_home)
    finally:
        Path.home = orig_home  # type: ignore[assignment]
        if orig_trae_env is None:
            os.environ.pop("TRAE_HOME", None)
        else:
            os.environ["TRAE_HOME"] = orig_trae_env
        delegate_cli.CONFIG_PATH = orig_cfg_path
        delegate_cli.HOST_VERIFY_PATH = orig_verify_path

    print(f"\nTRAE integration tests: {_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
