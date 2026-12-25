"""Pure-Python UI state aggregation for WinControl_MCP v0.3.9.

Single Source of Truth connecting:
- Configured Gemini accounts (`delegate.accounts`)
- Live forward MCP connections (`clients_snap`)
- Reverse browser / DevMode readiness (`probes`)
- Reverse delegation task queue (`delegate_snap`)
- Local host-agent rule integrations (`scan_connected_hosts`)

Zero Tkinter/GUI imports so every aggregation rule can be unit-tested directly.
"""
from __future__ import annotations

import time
from typing import Any

import delegate_cli
import gemini_skills


REASON_SHORT_ZH: dict[str, str] = {
    "tunnel_offline": "隧道未连通",
    "devmode_unavailable": "未开启 DevMode",
    "no_app_mention": "未填 @应用名",
    "account_rate_limited_fallback": "主力号冷却中",
}

MODE_EVENT_SHORT_ZH: dict[str, str] = {
    "task_mode_cooling": "Task冷却已退Chat",
    "task_quota_disabled": "Task额度受限已退Chat",
    "task_button_missing": "账号无Task已退Chat",
    "task_switch_unconfirmed": "Task切换未确认已退Chat",
    "chat_pending_stall_to_task": "Chat假死已自愈升Task",
    "chat_pending_stall_to_chat_auto": "Chat假死已兜底Auto",
    "chat_refusal_to_task": "短拒答已自愈升Task",
    "task_rate_limited_fallback_to_chat": "Task限流已回退Chat",
}


def _short_model_badge(resolved_model: str, ui_mode: str, thinking_level: str) -> str:
    m_raw = str(resolved_model or "").strip()
    ml = m_raw.lower()
    if "neon" in ml or "deeper" in ml:
        m_short = "Neon"
    elif "hydrogen" in ml or "everyday" in ml:
        m_short = "Hydrogen"
    elif "auto" in ml:
        m_short = "Auto"
    else:
        m_short = m_raw[:16] if m_raw else ""

    um = str(ui_mode or "").strip().lower()
    tl = str(thinking_level or "").strip().lower()
    parts: list[str] = []
    if um == "task":
        parts.append("Task")
        if m_short:
            parts.append(m_short)
    elif um == "chat":
        parts.append("Chat")
        if m_short and tl in ("low", "medium", "high"):
            parts.append(f"{m_short}({tl.capitalize()})")
        elif m_short:
            parts.append(m_short)
        elif tl in ("low", "medium", "high"):
            parts.append(tl.capitalize())
    elif m_short:
        parts.append(m_short)
    return " · ".join(parts)

DELEGATE_STATUS_ZH: dict[str, str] = {
    "queued": "排队中",
    "dispatched": "已派发",
    "running": "执行中",
    "awaiting_human": "等待你确认",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "needs_human": "需人工处理",
    "rate_limited": "触发限流",
}

ACTIVE_DELEGATE_STATUSES = {"queued", "dispatched", "running", "awaiting_human"}


def build_unified_accounts(
    cfg: dict[str, Any],
    clients_snap: dict[str, Any] | None,
    probes: list[dict[str, Any]] | None,
    delegate_snap: dict[str, Any] | None,
    *,
    include_local_unclaimed: bool = False,
) -> dict[str, Any]:
    """Merge configured Gemini accounts, CDP probes, and live MCP sessions into one canonical model.

    Returns:
        {
            "accounts": [ ... ],          # One unified card per configured Google/Gemini account
            "unclaimed_clients": [ ... ], # Remote unassigned MCP sessions that can be claimed into an account
            "ready_count": int,           # Deduplicated count of ready accounts (CDP online OR MCP active/executing)
            "executing_count": int,       # Deduplicated count of currently executing accounts
        }
    """
    configured = delegate_cli.get_accounts(cfg)
    skills_cache = gemini_skills.load_skills_cache()
    probe_map: dict[str, dict[str, Any]] = {
        str(p.get("account_id", "")): p for p in (probes or []) if isinstance(p, dict)
    }
    d_snap = delegate_snap if isinstance(delegate_snap, dict) else {}
    cooldowns = d_snap.get("cooldowns") if isinstance(d_snap.get("cooldowns"), dict) else {}
    tasks = d_snap.get("tasks") if isinstance(d_snap.get("tasks"), list) else []

    # Active reverse delegation tasks keyed by account_id or label (lowercase)
    active_del_by_key: dict[str, list[dict[str, Any]]] = {}
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if str(t.get("status", "")) in ACTIVE_DELEGATE_STATUSES:
            ak = str(t.get("account_id", "") or "").strip().lower()
            if ak:
                active_del_by_key.setdefault(ak, []).append(t)

    # Build bidirectional lookup for configured accounts (match by BOTH id and label)
    alias_to_acc_id: dict[str, str] = {}
    for acc in configured:
        aid = str(acc.get("id", "default")).strip()
        lbl = str(acc.get("label", "") or "").strip()
        if aid:
            alias_to_acc_id[aid.lower()] = aid
        if lbl and lbl.lower() not in alias_to_acc_id:
            alias_to_acc_id[lbl.lower()] = aid

    # Attach live forward MCP client buckets to configured accounts or unclaimed list
    snap = clients_snap if isinstance(clients_snap, dict) else {}
    raw_client_buckets = snap.get("accounts") if isinstance(snap.get("accounts"), list) else []

    matched_mcp: dict[str, list[dict[str, Any]]] = {}
    unclaimed: list[dict[str, Any]] = []

    for bucket in raw_client_buckets:
        if not isinstance(bucket, dict):
            continue
        is_local = bool(bucket.get("is_local"))
        raw_acc = str(bucket.get("raw_account", "") or "").strip()
        acc_name = str(bucket.get("account_name", "") or "").strip()
        gkey = str(bucket.get("group_key", "") or "").strip()

        target_aid: str | None = None
        for cand in (raw_acc, acc_name):
            if cand and cand.lower() in alias_to_acc_id:
                target_aid = alias_to_acc_id[cand.lower()]
                break
        if target_aid is None and gkey.startswith("acc:"):
            gk_tail = gkey[4:].strip().lower()
            if gk_tail in alias_to_acc_id:
                target_aid = alias_to_acc_id[gk_tail]

        if target_aid is not None:
            matched_mcp.setdefault(target_aid, []).append(bucket)
        else:
            if is_local and not include_local_unclaimed:
                continue
            unclaimed.append(bucket)

    unified_list: list[dict[str, Any]] = []
    ready_count = 0
    standby_count = 0
    executing_count = 0

    for acc in configured:
        aid = str(acc.get("id", "default")).strip()
        label = str(acc.get("label", aid) or aid).strip()
        rd = probe_map.get(aid) or {}

        cdp_ok = bool(rd.get("cdp_reachable", False))
        profile_initialized = bool(rd.get("profile_initialized", False))
        mcp_ready = bool(rd.get("mcp_ready", False))
        downgrade_reason = str(rd.get("downgrade_reason", "") or "")
        bmode = str(rd.get("browser_mode", acc.get("browser_mode", "managed_profile")) or "managed_profile")
        standby_ready = (not cdp_ok) and bmode == "managed_profile" and profile_initialized
        authuser = int(rd.get("authuser", acc.get("authuser", 0)) or 0)
        cdp_port = int(rd.get("cdp_port", acc.get("cdp_port", 9222)) or 9222)
        g_cd, c_cd, t_cd = delegate_cli.get_account_mode_cooldowns(cooldowns, aid)
        cd_rem = max(g_cd, min(c_cd, t_cd))
        acc_preset = delegate_cli.normalize_session_preset(acc.get("session_preset"), allow_inherit=True)

        mcp_buckets = matched_mcp.get(aid, [])
        mcp_status = "offline"
        mcp_tool_calls = 0
        mcp_last_seen = 0.0
        mcp_in_flight = 0
        for b in mcp_buckets:
            bst = str(b.get("status", "offline") or "offline")
            mcp_tool_calls += int(b.get("tool_calls", 0) or 0)
            mcp_last_seen = max(mcp_last_seen, float(b.get("last_seen", 0.0) or 0.0))
            mcp_in_flight += len(b.get("current_calls") or []) + len(b.get("bg_tasks") or [])
            if bst == "executing":
                mcp_status = "executing"
            elif bst == "active" and mcp_status != "executing":
                mcp_status = "active"
            elif bst == "idle" and mcp_status not in ("executing", "active"):
                mcp_status = "idle"

        del_active = active_del_by_key.get(aid.lower(), []) or active_del_by_key.get(label.lower(), [])
        is_executing = (mcp_status == "executing") or (mcp_in_flight > 0) or bool(del_active)
        is_ready = cdp_ok or standby_ready or (mcp_status in ("active", "executing")) or is_executing

        if is_ready:
            ready_count += 1
        if standby_ready and not is_executing and mcp_status not in ("active", "executing"):
            standby_count += 1
        if is_executing:
            executing_count += 1

        acc_skills_snap = skills_cache.get(aid) if isinstance(skills_cache, dict) else None
        acc_installed_skills = (
            [str(s.get("name", "")) for s in (acc_skills_snap.get("installed") or []) if isinstance(s, dict) and s.get("name")]
            if isinstance(acc_skills_snap, dict)
            else []
        )
        acc_skills_count = len(acc_installed_skills) if isinstance(acc_skills_snap, dict) else None
        acc_skills_synced_at = float(acc_skills_snap.get("fetched_at", 0.0) or 0.0) if isinstance(acc_skills_snap, dict) else 0.0

        unified_list.append({
            "id": aid,
            "label": label,
            "raw_account_cfg": acc,
            "browser_mode": bmode,
            "authuser": authuser,
            "cdp_port": cdp_port,
            "cdp_reachable": cdp_ok,
            "profile_initialized": profile_initialized,
            "standby_ready": standby_ready,
            "mcp_ready": mcp_ready,
            "downgrade_reason": downgrade_reason,
            "downgrade_short": REASON_SHORT_ZH.get(downgrade_reason, downgrade_reason),
            "cooldown_sec": cd_rem,
            "cooldown_chat_sec": c_cd,
            "cooldown_task_sec": t_cd,
            "session_preset": acc_preset,
            "session_preset_short": (
                delegate_cli.SESSION_PRESETS[acc_preset]["short_label"]
                if acc_preset in delegate_cli.SESSION_PRESETS
                else ""
            ),
            "mcp_status": mcp_status,
            "mcp_tool_calls": mcp_tool_calls,
            "mcp_last_seen": mcp_last_seen,
            "mcp_in_flight": mcp_in_flight,
            "delegate_active_count": len(del_active),
            "is_ready": is_ready,
            "is_executing": is_executing,
            "skills_count": acc_skills_count,
            "skills_synced_at": acc_skills_synced_at,
            "installed_skill_names": acc_installed_skills,
        })

    # Unclaimed active/executing remote sessions also contribute to global pill counts
    for u in unclaimed:
        ust = str(u.get("status", "offline") or "offline")
        if ust == "executing":
            ready_count += 1
            executing_count += 1
        elif ust == "active":
            ready_count += 1

    return {
        "accounts": unified_list,
        "unclaimed_clients": unclaimed,
        "ready_count": ready_count,
        "standby_count": standby_count,
        "executing_count": executing_count,
    }


_IMAGE_UI_NOISE_EXACT = {
    "edit",
    "download",
    "download full size",
    "share",
    "copy",
    "more",
}


def _is_gemini_image_ui_noise(text: str) -> bool:
    s = " ".join(str(text or "").strip().lower().split())
    if not s:
        return True
    if s in _IMAGE_UI_NOISE_EXACT:
        return True
    if s.startswith("you can also:") and "reusable style" in s:
        return True
    return False


def _fmt_bytes_short(n: int) -> str:
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{max(1, n // 1024)} KB"
    return f"{n} B"


def _format_image_activity_detail(t: dict[str, Any], *, st_raw: str, summary: str) -> str:
    imgs = t.get("images") if isinstance(t.get("images"), list) else []
    valid_imgs = [im for im in imgs if isinstance(im, dict) and (im.get("path") or im.get("rel_path"))]
    if valid_imgs:
        first = valid_imgs[0]
        raw_p = str(first.get("path") or first.get("rel_path") or "")
        fname = raw_p.replace("\\", "/").rsplit("/", 1)[-1] or "image.png"
        w = int(first.get("width") or 0)
        h = int(first.get("height") or 0)
        sz = _fmt_bytes_short(int(first.get("bytes") or 0))
        meta_parts: list[str] = []
        if w > 0 and h > 0:
            meta_parts.append(f"{w}×{h}")
        if sz:
            meta_parts.append(sz)
        meta_str = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        rel_p = str(first.get("rel_path") or raw_p).replace("\\", "/")
        if len(valid_imgs) > 1:
            base = f"{fname}{meta_str} 等 {len(valid_imgs)} 张 → {rel_p}"
        else:
            base = f"{fname}{meta_str} → {rel_p}"
        if str(t.get("manifest_path") or "").strip():
            base += " · 已写分镜清单"
        return base[:160]

    if st_raw in ("running", "queued", "dispatched", "awaiting_human"):
        out_dir = str(t.get("output_dir") or "").replace("\\", "/").strip("/")
        fname = str(t.get("filename") or "").strip()
        aspect = str(t.get("aspect") or "").strip()
        target = "/".join(x for x in (out_dir, fname) if x) or "工作区默认目录"
        asp_str = f" ({aspect})" if aspect else ""
        return f"正在出图 → {target}{asp_str}"[:160]

    err_code = str(t.get("error_code") or "").strip()
    err_msg = str(t.get("error") or "").replace("\n", " ").strip()
    if err_code == "no_image_generated":
        if summary and not _is_gemini_image_ui_noise(summary):
            return f"未生成有效图片 ({err_code})：{summary[:80]} · 可用 harvest 零额度补抓"[:160]
        return f"Gemini 未生成有效图片 ({err_code}) · 可用 harvest 零额度补抓"
    if err_msg:
        # Strip trailing UI button noise appended after colon
        for sep in ("：", ":"):
            if sep in err_msg:
                head, tail = err_msg.rsplit(sep, 1)
                if _is_gemini_image_ui_noise(tail):
                    err_msg = head.strip()
                    break
        return err_msg[:160]
    if summary and not _is_gemini_image_ui_noise(summary):
        return summary[:140]
    return ""


def build_unified_activity_feed(
    cfg: dict[str, Any],
    clients_snap: dict[str, Any] | None,
    delegate_snap: dict[str, Any] | None,
    *,
    loops_snap: dict[str, Any] | None = None,
    filter_kind: str = "all",
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Build a single chronological activity stream merging forward MCP calls & reverse delegate tasks."""
    # Map acc_id -> human label so forward `/a/acc_67638/mcp` displays cleanly as `deancyla`
    id_to_label: dict[str, str] = {}
    for acc in delegate_cli.get_accounts(cfg):
        aid = str(acc.get("id", "")).strip()
        lbl = str(acc.get("label", aid) or aid).strip()
        if aid:
            id_to_label[aid.lower()] = lbl

    items: list[dict[str, Any]] = []
    now = time.time()

    # 1. Forward MCP calls (in-flight + recent actions)
    if filter_kind in ("all", "forward"):
        snap = clients_snap if isinstance(clients_snap, dict) else {}
        for bucket in (snap.get("accounts") or []):
            if not isinstance(bucket, dict) or bucket.get("is_local"):
                continue
            raw_acc = str(bucket.get("raw_account", "") or "").strip()
            acc_name = str(bucket.get("account_name", "") or "Gemini").strip()
            display_acc = id_to_label.get(raw_acc.lower()) or id_to_label.get(acc_name.lower()) or acc_name

            for call in (bucket.get("current_calls") or []):
                if not isinstance(call, dict):
                    continue
                ts = float(call.get("started_at", now) or now)
                act_zh = str(call.get("action_zh") or call.get("tool") or "工具调用")
                svc = str(call.get("service_label") or "MCP")
                summ = str(call.get("summary") or "").strip()
                items.append({
                    "kind": "forward",
                    "ts": ts,
                    "source": display_acc,
                    "status": "running",
                    "status_cn": "执行中",
                    "badge": f"正向 · {svc}",
                    "title": f"{act_zh}" + (f" — {summ}" if summ else ""),
                    "detail": "",
                    "downgraded": False,
                    "ok": True,
                })

            for act in (bucket.get("recent_actions") or []):
                if not isinstance(act, dict):
                    continue
                ok = bool(act.get("ok", True))
                tool_name = str(act.get("tool") or "").strip().lower()
                # Skip noisy protocol-level handshakes (initialize / tools/list) unless failed
                if ok and tool_name in ("initialize", "tools/list", "notifications/initialized"):
                    continue
                ts = float(act.get("ts", 0.0) or 0.0)
                act_zh = str(act.get("action_zh") or act.get("tool") or "操作")
                svc = str(act.get("service_label") or "MCP")
                summ = str(act.get("summary") or "").strip()
                dur = int(act.get("duration_ms", 0) or 0)
                dur_txt = f"{dur}ms" if dur > 0 else ""
                items.append({
                    "kind": "forward",
                    "ts": ts,
                    "source": display_acc,
                    "status": "completed" if ok else "failed",
                    "status_cn": "成功" if ok else "失败",
                    "badge": f"正向 · {svc}",
                    "title": f"{act_zh}" + (f" — {summ}" if summ else ""),
                    "detail": dur_txt,
                    "downgraded": False,
                    "ok": ok,
                })

    # 2. Reverse delegation tasks
    if filter_kind in ("all", "delegate"):
        loop_map: dict[str, dict[str, Any]] = {}
        if isinstance(loops_snap, dict):
            for lp in (loops_snap.get("loops") or []):
                if isinstance(lp, dict) and lp.get("loop_id"):
                    loop_map[str(lp["loop_id"])] = lp
        d_snap = delegate_snap if isinstance(delegate_snap, dict) else {}
        for t in (d_snap.get("tasks") or [])[:25]:
            if not isinstance(t, dict):
                continue
            ts = float(t.get("updated_at") or t.get("created_at") or 0.0)
            st_raw = str(t.get("status", "") or "")
            st_cn = DELEGATE_STATUS_ZH.get(st_raw, st_raw)
            host = str(t.get("host_agent", "cli") or "cli")
            tid = str(t.get("task_id", "") or "")
            lid = str(t.get("loop_id", "") or "").strip()
            downgraded = bool(t.get("downgraded", False))
            dg_reason = str(t.get("downgrade_reason", "") or "")
            exec_mode = str(t.get("execution_mode", "") or "")
            if lid:
                lp_info = loop_map.get(lid) or {}
                r_lbl = str(lp_info.get("round_label") or "").strip()
                lp_tag = f"Beta 闭环 · R{r_lbl}" if r_lbl else "Beta 闭环"
                mode_tag = f"反向 · 🔁 {lp_tag}"
            elif downgraded:
                mode_tag = f"反向 · 📦 简化模式({REASON_SHORT_ZH.get(dg_reason, dg_reason)})"
            elif exec_mode == "image_gen":
                imgs_n = len(t.get("images") or []) if isinstance(t.get("images"), list) else 0
                mode_tag = f"反向 · 🎨 出图优化({imgs_n}张)" if imgs_n > 0 else "反向 · 🎨 出图优化"
            elif exec_mode == "mcp_duplex":
                mode_tag = "反向 · ⚡ 完整模式"
            else:
                mode_tag = "反向 · 省额委派"

            sess_tag = _short_model_badge(
                str(t.get("resolved_model", "") or ""),
                str(t.get("resolved_ui_mode") or ("" if t.get("ui_mode") == "inherit" else t.get("ui_mode", "")) or ""),
                str(t.get("resolved_thinking_level", "") or ""),
            )
            if sess_tag:
                mode_tag = f"{mode_tag} · {sess_tag}"

            prompt = str(t.get("prompt") or t.get("prompt_preview") or "").replace("\n", " ").strip()
            summary = str(t.get("summary", "") or "").replace("\n", " ").strip()
            if exec_mode == "image_gen":
                detail = _format_image_activity_detail(t, st_raw=st_raw, summary=summary)
                if not detail:
                    detail = str(t.get("downgrade_message", "") or "")[:140]
            else:
                detail = summary[:140] if summary else str(t.get("downgrade_message", "") or "")[:140]
            evt_tags: list[str] = []
            esc_r = str(t.get("mode_escalated_reason", "") or "")
            fb_r = str(t.get("ui_mode_fallback_reason", "") or "")
            if esc_r:
                evt_tags.append(MODE_EVENT_SHORT_ZH.get(esc_r, esc_r))
            if fb_r:
                evt_tags.append(MODE_EVENT_SHORT_ZH.get(fb_r, fb_r))
            if evt_tags:
                prefix = "[" + " / ".join(evt_tags) + "] "
                detail = (prefix + detail)[:160]
            items.append({
                "kind": "delegate",
                "ts": ts,
                "source": host,
                "task_id": tid,
                "status": st_raw,
                "status_cn": st_cn,
                "badge": mode_tag,
                "title": prompt[:110] + ("..." if len(prompt) > 110 else ""),
                "detail": detail,
                "downgraded": downgraded,
                "loop_id": lid,
                "ok": st_raw not in ("failed", "cancelled", "rate_limited"),
            })

        if isinstance(loops_snap, dict):
            seen_lids = {str(it.get("loop_id") or "") for it in items if it.get("loop_id")}
            for lp in (loops_snap.get("loops") or [])[:10]:
                if not isinstance(lp, dict):
                    continue
                lid_l = str(lp.get("loop_id") or "")
                if not lid_l or lid_l in seen_lids:
                    continue
                st_l = str(lp.get("status") or "active")
                if st_l not in ("active", "waiting_web", "waiting_local", "halted_needs_human"):
                    continue
                r_lbl = str(lp.get("round_label") or "0/3")
                items.append({
                    "kind": "delegate",
                    "ts": float(lp.get("updated_at") or lp.get("created_at") or now),
                    "source": str(lp.get("host_agent") or "cli"),
                    "task_id": str(lp.get("last_task_id") or ""),
                    "loop_id": lid_l,
                    "status": "running" if st_l in ("active", "waiting_web", "waiting_local") else "awaiting_human",
                    "status_cn": str(lp.get("status_zh") or st_l),
                    "badge": f"反向 · 🔁 Beta 闭环 · R{r_lbl}",
                    "title": str(lp.get("goal") or "")[:110],
                    "detail": str(lp.get("stop_reason") or f"下一步：{lp.get('next_action', '')}")[:140],
                    "downgraded": False,
                    "ok": True,
                })

    items.sort(key=lambda x: (0 if x["status"] in ("running", "queued", "dispatched", "awaiting_human") else 1, -float(x.get("ts", 0.0))))
    return items[:limit]


def _format_relative_age(ts: float, now: float | None = None) -> str:
    if ts <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0, int(cur - ts))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60} 分钟前"
    if diff < 86400:
        return f"{diff // 3600} 小时前"
    return f"{diff // 86400} 天前"


def summarize_local_agents(hosts: list[dict[str, Any]] | None, *, now: float | None = None) -> dict[str, Any]:
    """Group disk-verified host rules into fixed global rows (Antigravity/Codex/Claude/TRAE/WorkBuddy) + project items."""
    verifications = delegate_cli.load_host_verifications()
    global_rows: dict[str, dict[str, Any]] = {}
    for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        gt = delegate_cli.global_rule_target(ag)
        vrec = verifications.get(ag) or {}
        last_ver = float(vrec.get("last_verified_at", 0.0) or 0.0)
        trig = delegate_cli.trigger_syntax_for_agent(ag)
        global_rows[ag] = {
            "agent": ag,
            "connected": False,
            "rule_path": str(gt[1]) if gt else "",
            "target_dir": str(gt[0]) if gt else "",
            "installed_version": "",
            "latest_version": delegate_cli.SKILL_VERSION,
            "needs_upgrade": False,
            "cli_path_valid": True,
            "legacy_rule_found": False,
            "host_detected": delegate_cli.detect_host_installed(ag),
            "trigger_syntax": trig,
            "verify_prompt": f"{trig} 自检",
            "last_verified_at": last_ver,
            "verified_age_text": _format_relative_age(last_ver, now=now) if last_ver > 0 else "",
            "status_level": "uninstalled",
            "status_text": "未接入",
        }

    project_items: list[dict[str, Any]] = []
    for h in (hosts or []):
        if not isinstance(h, dict):
            continue
        ag = str(h.get("agent", "") or "").strip().lower()
        sc = str(h.get("scope", "project") or "project").strip().lower()
        is_v = bool(h.get("valid", False))
        if sc == "global" and ag in global_rows:
            row = global_rows[ag]
            if is_v:
                row["connected"] = True
                row["rule_path"] = str(h.get("rule_path", "") or row["rule_path"])
                row["target_dir"] = str(h.get("target_dir", "") or row["target_dir"])
                inst_ver = str(h.get("installed_version", "") or "")
                needs_up = bool(h.get("needs_upgrade", False))
                cli_ok = bool(h.get("cli_path_valid", True))
                legacy = bool(h.get("legacy_rule_found", False))
                last_ver = float(h.get("last_verified_at", 0.0) or row["last_verified_at"] or 0.0)
                if "host_detected" in h:
                    row["host_detected"] = bool(h.get("host_detected"))
                row["installed_version"] = inst_ver
                row["needs_upgrade"] = needs_up
                row["cli_path_valid"] = cli_ok
                row["legacy_rule_found"] = legacy
                row["last_verified_at"] = last_ver
                row["verified_age_text"] = _format_relative_age(last_ver, now=now) if last_ver > 0 else ""

                if not cli_ok:
                    row["status_level"] = "needs_attention"
                    row["status_text"] = "Skill 路径失效 · 需修复"
                elif legacy or needs_up:
                    row["status_level"] = "needs_attention"
                    row["status_text"] = (
                        f"旧规则待迁移至 v{delegate_cli.SKILL_VERSION}"
                        if legacy
                        else f"v{inst_ver or '?'} · 可升级至 v{delegate_cli.SKILL_VERSION}"
                    )
                elif last_ver > 0:
                    row["status_level"] = "verified"
                    row["status_text"] = f"已验证 · {row['verified_age_text']}"
                else:
                    row["status_level"] = "installed_unverified"
                    row["status_text"] = f"已安装 v{inst_ver or delegate_cli.SKILL_VERSION} · 待验证"
        else:
            project_items.append(h)

    upgradeable_global = sum(
        1
        for r in global_rows.values()
        if r["connected"] and (r["needs_upgrade"] or not r["cli_path_valid"] or r["legacy_rule_found"])
    )
    upgradeable_proj = sum(
        1
        for p in project_items
        if p.get("valid") and (p.get("needs_upgrade") or not p.get("cli_path_valid", True))
    )
    return {
        "global_rows": global_rows,
        "project_items": project_items,
        "total_valid": sum(1 for r in global_rows.values() if r["connected"]) + sum(1 for p in project_items if p.get("valid")),
        "total_verified": sum(1 for r in global_rows.values() if r["status_level"] == "verified"),
        "upgradeable_count": upgradeable_global + upgradeable_proj,
    }
