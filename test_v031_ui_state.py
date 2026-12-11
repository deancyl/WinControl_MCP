"""Unit tests for WinControl_MCP v0.3.1 pure UI state aggregation (ui_state.py)."""
from __future__ import annotations

import time
from typing import Any

import ui_state

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" ({detail})" if detail else ""))


def test_unified_accounts_dedup_and_bidirectional_match() -> None:
    cfg: dict[str, Any] = {
        "delegate": {
            "accounts": [
                {"id": "acc_67638", "label": "deancyla", "browser_mode": "managed_profile", "cdp_port": 9223, "devmode_enabled": True, "app_mention": "WinControl"},
                {"id": "main_u7", "label": "主浏览器 u/7", "browser_mode": "attach_existing", "cdp_port": 9222, "authuser": 7, "devmode_enabled": True, "app_mention": "WinControl"},
            ]
        }
    }
    probes = [
        {"account_id": "acc_67638", "label": "deancyla", "cdp_reachable": True, "mcp_ready": True, "downgrade_reason": "", "browser_mode": "managed_profile", "cdp_port": 9223, "authuser": 0},
        {"account_id": "main_u7", "label": "主浏览器 u/7", "cdp_reachable": False, "mcp_ready": True, "downgrade_reason": "", "browser_mode": "attach_existing", "cdp_port": 9222, "authuser": 7},
    ]
    # Forward MCP connects using acc_67638 (the URL id) AND another anonymous remote client connects
    clients_snap = {
        "accounts": [
            {
                "group_key": "acc:acc_67638",
                "account_name": "acc_67638",
                "raw_account": "acc_67638",
                "is_local": False,
                "status": "active",
                "tool_calls": 12,
                "last_seen": time.time(),
                "current_calls": [],
                "bg_tasks": [],
                "recent_actions": [
                    {"ts": time.time() - 5, "service_label": "文件读写", "action_zh": "读取文件", "tool": "win_read", "summary": "server.py", "duration_ms": 14, "ok": True}
                ],
            },
            {
                "group_key": "default:gemini",
                "account_name": "未命名 Gemini 账号 (默认入口)",
                "raw_account": "",
                "is_local": False,
                "status": "idle",
                "tool_calls": 2,
                "last_seen": time.time() - 120,
                "current_calls": [],
                "bg_tasks": [],
                "recent_actions": [],
            },
            {
                "group_key": "local:localhost",
                "account_name": "本机调试 (localhost)",
                "raw_account": "",
                "is_local": True,
                "status": "active",
                "tool_calls": 5,
                "last_seen": time.time(),
                "current_calls": [],
                "bg_tasks": [],
                "recent_actions": [],
            },
        ]
    }
    d_snap = {"tasks": [], "cooldowns": {}}

    res = ui_state.build_unified_accounts(cfg, clients_snap, probes, d_snap)
    # deancyla has BOTH CDP online AND forward MCP active -> MUST count as 1 ready (deduped!), NOT 2
    check("dedup_ready_count_equals_1", res["ready_count"] == 1 and res["executing_count"] == 0, f"ready={res['ready_count']}, exec={res['executing_count']}")
    deancyla = next(a for a in res["accounts"] if a["id"] == "acc_67638")
    check("bidirectional_match_attaches_mcp_to_deancyla", deancyla["mcp_status"] == "active" and deancyla["mcp_tool_calls"] == 12)
    check("unclaimed_contains_only_remote_anonymous", len(res["unclaimed_clients"]) == 1 and res["unclaimed_clients"][0]["group_key"] == "default:gemini")

    # Now add a running reverse delegate task on acc_67638 -> executing_count becomes 1
    d_snap_running = {
        "tasks": [{"task_id": "dl_1", "account_id": "acc_67638", "status": "running", "host_agent": "antigravity", "prompt": "review code", "execution_mode": "mcp_duplex", "updated_at": time.time()}],
        "cooldowns": {},
    }
    res2 = ui_state.build_unified_accounts(cfg, clients_snap, probes, d_snap_running)
    check("executing_count_tracks_reverse_delegate", res2["ready_count"] == 1 and res2["executing_count"] == 1)

    # Activity feed merges forward + delegate and maps acc_67638 -> deancyla
    feed_all = ui_state.build_unified_activity_feed(cfg, clients_snap, d_snap_running, filter_kind="all")
    check("feed_all_has_both_kinds", len(feed_all) == 2 and feed_all[0]["kind"] == "delegate" and feed_all[1]["kind"] == "forward")
    check("feed_maps_acc_id_to_human_label", feed_all[1]["source"] == "deancyla", f"source={feed_all[1]['source']}")
    feed_fwd = ui_state.build_unified_activity_feed(cfg, clients_snap, d_snap_running, filter_kind="forward")
    feed_del = ui_state.build_unified_activity_feed(cfg, clients_snap, d_snap_running, filter_kind="delegate")
    check("feed_filters_accurately", len(feed_fwd) == 1 and feed_fwd[0]["kind"] == "forward" and len(feed_del) == 1 and feed_del[0]["kind"] == "delegate")


def test_summarize_local_agents() -> None:
    hosts = [
        {"agent": "antigravity", "scope": "global", "target_dir": "C:/Users/u/.gemini/config/skills/wincontrol-delegate", "rule_path": "C:/Users/u/.gemini/config/skills/wincontrol-delegate/SKILL.md", "valid": True},
        {"agent": "codex", "scope": "project", "target_dir": "D:/repoA", "rule_path": "D:/repoA/AGENTS.md", "valid": True},
        {"agent": "cursor", "scope": "project", "target_dir": "D:/repoB", "rule_path": "D:/repoB/.cursor/rules/wincontrol-delegate.mdc", "valid": False},
    ]
    s = ui_state.summarize_local_agents(hosts)
    check("global_row_antigravity_connected", s["global_rows"]["antigravity"]["connected"] is True)
    check("global_row_codex_not_connected", s["global_rows"]["codex"]["connected"] is False)
    check("project_items_separated", len(s["project_items"]) == 2 and s["total_valid"] == 2)


def main() -> int:
    test_unified_accounts_dedup_and_bidirectional_match()
    test_summarize_local_agents()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\nSummary: {passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
