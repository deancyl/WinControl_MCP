"""Internal loopback management API (`/_internal/*`), `/transfer`, and client snapshot/ETag builders."""

from __future__ import annotations

import asyncio as _asyncio
import hashlib
import hmac
import json
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from starlette.responses import FileResponse, JSONResponse, Response

import loop_bus
import task_bus

_SERVER_MOD: Any = None


def bind_server(mod: Any) -> None:
    """Bind the host `server` module (supports both `import server` and `__main__`)."""
    global _SERVER_MOD
    _SERVER_MOD = mod


def _srv() -> Any:
    if _SERVER_MOD is not None:
        return _SERVER_MOD
    return sys.modules.get("server") or sys.modules["__main__"]


_INTERNAL_PATHS: frozenset[str] = frozenset({
    "/_internal/clients",
    "/_internal/clients/clear",
    "/_internal/clients/alias",
    "/_internal/clients/remove",
    "/_internal/checkpoints",
    "/_internal/checkpoints/diff",
    "/_internal/checkpoints/restore",
    "/_internal/security/pause",
    "/_internal/delegate/tasks",
    "/_internal/delegate/task",
    "/_internal/delegate/create",
    "/_internal/delegate/slot",
    "/_internal/delegate/tab_lease",
    "/_internal/delegate/update",
    "/_internal/delegate/report",
    "/_internal/delegate/media_guard",
    "/_internal/delegate/wait",
    "/_internal/delegate/cooldown",
    "/_internal/delegate/cancel",
    "/_internal/delegate/toggle",
    "/_internal/delegate/ensure_chrome",
    "/_internal/loop/list",
    "/_internal/loop/get",
    "/_internal/loop/create",
    "/_internal/loop/update",
    "/_internal/loop/record",
    "/_internal/loop/sync",
    "/_internal/loop/resume",
    "/_internal/loop/stop",
})


def _build_clients_snapshot() -> dict[str, Any]:
    s = _srv()
    now = time.time()
    running_tasks: list[dict[str, Any]] = []
    bg_by_client: dict[str, list[dict[str, Any]]] = {}
    with s._TASKS_LOCK:
        for t in s._TASKS.values():
            if t.exit_code is None:
                item = {
                    "task_id": t.task_id,
                    "pid": t.pid,
                    "command": s._redact_log_text(t.command)[:80],
                    "elapsed_sec": round(max(0.0, now - t.started_at), 1),
                    "client_id": t.client_id,
                }
                running_tasks.append(item)
                if t.client_id:
                    bg_by_client.setdefault(t.client_id, []).append(item)

    status_rank = {"executing": 0, "active": 1, "idle": 2, "offline": 3}
    counts = {"executing": 0, "active": 0, "idle": 0, "offline": 0}
    client_rows: list[dict[str, Any]] = []
    account_buckets: dict[str, dict[str, Any]] = {}

    with s._CLIENTS_LOCK:
        for rec in s._CLIENTS.values():
            bg_list = bg_by_client.get(rec.client_id, [])
            st = s._compute_client_status(rec, len(bg_list), now)
            counts[st] += 1
            eff_acc, eff_task, is_assigned = s._effective_account_for(rec)
            cur_calls = [
                {
                    "tool": c.tool,
                    "summary": c.summary,
                    "service_key": c.service_key,
                    "service_label": c.service_label,
                    "action_zh": c.action_zh,
                    "task_name": eff_task,
                    "session_tag": c.session_tag,
                    "started_at": c.started_at,
                    "elapsed_sec": round(max(0.0, now - c.started_at), 1),
                }
                for c in sorted(rec.in_flight.values(), key=lambda x: x.started_at)
            ]
            recent_list = [
                {
                    "ts": a.ts,
                    "ago_sec": round(max(0.0, now - a.ts), 1),
                    "service_key": a.service_key,
                    "service_label": a.service_label,
                    "action_zh": a.action_zh,
                    "tool": a.tool,
                    "summary": a.summary,
                    "duration_ms": a.duration_ms,
                    "ok": a.ok,
                    "task_name": eff_task or a.task_name,
                    "session_tag": a.session_tag,
                }
                for a in rec.recent_actions
            ]
            row = {
                "client_id": rec.client_id,
                "label": rec.label,
                "account": eff_acc,
                "task_name": eff_task,
                "is_assigned": is_assigned,
                "is_named": rec.is_named,
                "is_local": rec.is_local,
                "status": st,
                "ip_group": rec.ip_group,
                "last_ip": rec.last_ip,
                "client_info": rec.client_info or rec.user_agent,
                "first_seen": rec.first_seen,
                "last_seen": rec.last_seen,
                "ago_sec": round(max(0.0, now - rec.last_seen), 1),
                "total_requests": rec.total_requests,
                "tool_calls": rec.tool_calls,
                "last_method": rec.last_method,
                "last_tool": rec.last_tool,
                "last_summary": rec.last_summary,
                "last_action_zh": rec.last_action_zh,
                "last_service_label": rec.last_service_label,
                "last_duration_ms": rec.last_duration_ms,
                "last_ok": rec.last_ok,
                "active_sse": rec.active_sse,
                "used_services": dict(rec.used_services),
                "recent_actions": recent_list,
                "current_calls": cur_calls,
                "bg_tasks": bg_list,
            }
            client_rows.append(row)

            # Group into account bucket (view-layer normalization prevents IP-rotation card splits)
            if is_assigned:
                bkey = f"acc:{eff_acc}"
                display_name = eff_acc
            elif rec.is_local:
                bkey = "local:localhost"
                display_name = "本机调试 (localhost)"
            else:
                bkey, display_name = s._resolve_default_group_key(rec.user_agent, rec.client_info)

            b = account_buckets.get(bkey)
            if b is None:
                b = {
                    "group_key": bkey,
                    "account_name": display_name,
                    "raw_account": eff_acc,
                    "is_assigned": is_assigned,
                    "is_local": rec.is_local,
                    "primary_client_id": rec.client_id,
                    "client_ids": [],
                    "task_names": [],
                    "ip_groups": [],
                    "status": st,
                    "first_seen": rec.first_seen,
                    "last_seen": rec.last_seen,
                    "total_requests": 0,
                    "tool_calls": 0,
                    "active_sse": 0,
                    "used_services": {},
                    "current_calls": [],
                    "bg_tasks": [],
                    "recent_actions": [],
                }
                account_buckets[bkey] = b

            b["client_ids"].append(rec.client_id)
            if eff_task and eff_task not in b["task_names"]:
                b["task_names"].append(eff_task)
            if rec.ip_group and rec.ip_group not in b["ip_groups"]:
                b["ip_groups"].append(rec.ip_group)
            b["is_local"] = b["is_local"] and rec.is_local
            if status_rank.get(st, 9) < status_rank.get(b["status"], 9):
                b["status"] = st
            b["first_seen"] = min(b["first_seen"], rec.first_seen) if b["first_seen"] > 0 else rec.first_seen
            if rec.last_seen >= b["last_seen"]:
                b["last_seen"] = rec.last_seen
                b["primary_client_id"] = rec.client_id
            b["total_requests"] += rec.total_requests
            b["tool_calls"] += rec.tool_calls
            b["active_sse"] += rec.active_sse
            for sk, cnt in rec.used_services.items():
                b["used_services"][sk] = b["used_services"].get(sk, 0) + cnt
            b["current_calls"].extend(cur_calls)
            b["bg_tasks"].extend(bg_list)
            b["recent_actions"].extend(recent_list)

    client_rows.sort(key=lambda r: (status_rank.get(r["status"], 9), -float(r["last_seen"])))

    account_rows: list[dict[str, Any]] = []
    remote_counts = {"executing": 0, "active": 0, "idle": 0, "offline": 0}
    for b in account_buckets.values():
        b["ago_sec"] = round(max(0.0, now - float(b["last_seen"])), 1)
        in_flight_starts = [float(c["started_at"]) for c in b["current_calls"] if c.get("started_at")]
        b["in_flight_started_at"] = min(in_flight_starts) if in_flight_starts else 0.0
        b["recent_actions"].sort(key=lambda x: -float(x["ts"]))
        b["recent_actions"] = b["recent_actions"][:10]
        b["used_services_sorted"] = sorted(
            [{"service": k, "count": v} for k, v in b["used_services"].items()],
            key=lambda x: -x["count"],
        )
        account_rows.append(b)
        if not b["is_local"]:
            remote_counts[b["status"]] += 1

    account_rows.sort(
        key=lambda a: (1 if a["is_local"] else 0, status_rank.get(a["status"], 9), -float(a["last_seen"]))
    )

    return {
        "now": now,
        "server_now": now,
        "version": s._CLIENTS_VERSION,
        "summary": {
            "total": len(client_rows),
            "executing": counts["executing"],
            "active": counts["active"],
            "idle": counts["idle"],
            "offline": counts["offline"],
            "bg_tasks_running": len(running_tasks),
        },
        "remote_summary": {
            "total": sum(remote_counts.values()),
            "executing": remote_counts["executing"],
            "active": remote_counts["active"],
            "idle": remote_counts["idle"],
            "offline": remote_counts["offline"],
            "bg_tasks_running": len(running_tasks),
        },
        "accounts": account_rows,
        "clients": client_rows,
        "running_tasks": running_tasks,
        "writes_paused": s._is_writes_paused(),
        "checkpoint_count": min(s.CHECKPOINT_STORE.count_checkpoints(), 80),
    }


def _build_clients_etag_response(headers: dict[bytes, bytes]) -> Response:
    s = _srv()
    snap = s._build_clients_snapshot()
    status_sig = [[a["group_key"], a["status"]] for a in snap["accounts"]]
    etag_payload = json.dumps(
        {
            "v": snap.get("version", s._CLIENTS_VERSION),
            "s": status_sig,
            "wp": bool(snap.get("writes_paused", False)),
            "cc": int(snap.get("checkpoint_count", 0) or 0),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    etag = f'W/"{hashlib.blake2b(etag_payload, digest_size=8).hexdigest()}"'
    inm = headers.get(b"if-none-match", b"").decode("latin-1", errors="ignore").strip()
    if inm and inm == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-store"})
    return JSONResponse(snap, headers={"ETag": etag, "Cache-Control": "no-store"})


async def _read_json_body(receive: Any, max_bytes: int = 65536) -> dict[str, Any]:
    buf = bytearray()
    while len(buf) < max_bytes:
        msg = await receive()
        if msg.get("type") != "http.request":
            break
        buf.extend(msg.get("body", b""))
        if not msg.get("more_body", False):
            break
    try:
        data = json.loads(bytes(buf).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _handle_transfer_request(scope: dict[str, Any], receive: Any, send: Any) -> None:
    s = _srv()
    qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8"))
    tok = (qs.get("token") or [""])[0]
    try:
        rel_p = s._verify_transfer_token(tok)
        fp = s._safe_path(rel_p)
        if not fp.is_file():
            resp = JSONResponse({"error": "File not found"}, status_code=404)
            await resp(scope, receive, send)
            return
        resp = FileResponse(str(fp), filename=fp.name)
        await resp(scope, receive, send)
    except Exception as exc:
        s.logger.warning("Transfer rejected (%s): %s", type(exc).__name__, exc)
        resp = JSONResponse({"error": str(exc)}, status_code=403)
        await resp(scope, receive, send)


async def _handle_internal_clients_or_cp(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    s = _srv()
    if path == "/_internal/clients/clear" and method == "POST":
        return JSONResponse({"ok": True, "removed": s._clear_offline_clients()})
    if path == "/_internal/clients/alias" and method == "POST":
        body = await _read_json_body(receive)
        cid = str(body.get("client_id", "") or "").strip()
        cids = body.get("client_ids")
        account = str(body.get("account", "") or "")
        task_name = str(body.get("task", "") or "")
        targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
        if not targets:
            return JSONResponse({"ok": False, "error": "client_id required"}, status_code=400)
        saved_acc, saved_task = "", ""
        for t_cid in targets:
            saved_acc, saved_task = s._save_client_alias(t_cid, account, task_name)
        return JSONResponse({"ok": True, "account": saved_acc, "task": saved_task, "updated": len(targets)})
    if path == "/_internal/clients/remove" and method == "POST":
        body = await _read_json_body(receive)
        local_only = bool(body.get("local_only", False))
        cids = body.get("client_ids")
        cid = str(body.get("client_id", "") or "").strip()
        targets = [str(x).strip() for x in cids if str(x).strip()] if isinstance(cids, list) else ([cid] if cid else [])
        return JSONResponse({"ok": True, "removed": s._remove_clients(targets, local_only=local_only)})
    if path == "/_internal/checkpoints":
        return JSONResponse({"ok": True, "checkpoints": s.CHECKPOINT_STORE.list_checkpoints(limit=40)})
    if path == "/_internal/checkpoints/diff" and method == "POST":
        body = await _read_json_body(receive)
        cp_id = str(body.get("id", "") or "").strip()
        try:
            res = s.CHECKPOINT_STORE.diff_checkpoint(cp_id, s._safe_path)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    if path == "/_internal/checkpoints/restore" and method == "POST":
        body = await _read_json_body(receive)
        cp_id = str(body.get("id", "") or "").strip()
        force_flag = bool(body.get("force", False))
        try:
            res = s.CHECKPOINT_STORE.restore_checkpoint(cp_id, s._safe_path, force=force_flag)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        if res.get("ok"):
            s._audit("local_checkpoint_restore", f"cp={cp_id} path={res.get('display_path', '')} force={force_flag}")
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    if path == "/_internal/security/pause" and method == "POST":
        body = await _read_json_body(receive)
        paused = s._set_writes_paused(bool(body.get("paused", False)))
        return JSONResponse({"ok": True, "writes_paused": paused})
    return None


async def _handle_internal_delegate_ensure_chrome(receive: Any) -> Response:
    s = _srv()
    body = await _read_json_body(receive)
    req_acc = str(body.get("account_id", "") or "").strip()
    visible = bool(body.get("visible", False))
    open_url = str(body.get("open_url", "") or "").strip()
    # Security boundary: only resolve account & chrome_path from local config.json, never from request body.
    cfg_now = s._load_config()
    dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
    raw_accs = dcfg.get("accounts") if isinstance(dcfg.get("accounts"), list) else []
    acc_obj: dict[str, Any] | None = None
    if req_acc:
        for a in raw_accs:
            if isinstance(a, dict) and (str(a.get("id", "")) == req_acc or str(a.get("label", "")) == req_acc):
                acc_obj = a
                break
    elif raw_accs and isinstance(raw_accs[0], dict):
        acc_obj = raw_accs[0]
    if not acc_obj:
        return JSONResponse(
            {"ok": False, "error": "account_not_found", "message": f"未在本地配置中找到账号: {req_acc or '(default)'}"},
            status_code=404,
        )
    chrome_path = str(dcfg.get("chrome_path", "") or "")
    try:
        import cdp_driver as _cdp_drv
        ok_ch, ch_msg = await _asyncio.to_thread(
            _cdp_drv.launch_account_chrome,
            acc_obj,
            chrome_path=chrome_path,
            open_url=open_url,
            visible=visible,
        )
    except Exception as exc:
        ok_ch, ch_msg = False, f"网关拉起托管 Chrome 异常: {exc}"
    s._audit("delegate_ensure_chrome", f"account={acc_obj.get('id', '')} ok={ok_ch} msg={ch_msg[:120]}")
    return JSONResponse(
        {
            "ok": bool(ok_ch),
            "message": ch_msg,
            "account_id": str(acc_obj.get("id", "")),
            "cdp_port": int(acc_obj.get("cdp_port", 9222) or 9222),
            "via": "gateway",
        },
        status_code=200,
    )


async def _handle_internal_delegate(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    s = _srv()
    if path == "/_internal/delegate/tasks":
        return JSONResponse({
            "ok": True,
            "enabled": s._is_delegate_enabled(),
            "last_verified": s.TASK_BUS.get_last_verified_success(),
            "tasks": s.TASK_BUS.list_tasks(limit=40),
            "human_events": s.TASK_BUS.get_active_human_events(),
            "cooldowns": s.TASK_BUS.list_cooldowns(),
        })
    if path == "/_internal/delegate/toggle" and method == "POST":
        body = await _read_json_body(receive)
        return JSONResponse({"ok": True, "enabled": s._set_delegate_enabled(bool(body.get("enabled", False)))})
    if path == "/_internal/delegate/task":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        tid = (qs.get("id", [""])[0] or "").strip()
        t = s.TASK_BUS.get_task(tid) if tid else None
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "task": t, "report": s.TASK_BUS.build_compact_report(t)})
    if path == "/_internal/delegate/create" and method == "POST":
        if not s._is_delegate_enabled():
            return JSONResponse(
                {
                    "ok": False,
                    "error": "delegate_disabled",
                    "message": "省额委派模式当前已关闭。请在 WinControl 控制台顶部或首页开启「省额委派」总开关后重试。",
                },
                status_code=403,
            )
        body = await _read_json_body(receive)
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
        max_concurrent = max(
            1,
            int(
                dcfg.get("max_concurrent_per_account", task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT)
                or task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT
            ),
        )
        wait_slot_timeout = max(
            0.0,
            float(
                body.get("wait_slot_timeout_sec")
                if body.get("wait_slot_timeout_sec") is not None
                else (dcfg.get("concurrency_wait_timeout_sec", 0) or 0)
            ),
        )
        create_kwargs = dict(
            prompt=str(body.get("prompt", "") or ""),
            cwd=str(body.get("cwd", str(s.DEFAULT_ROOT)) or str(s.DEFAULT_ROOT)),
            host_agent=str(body.get("host_agent", "cli") or "cli"),
            requested_mode=str(body.get("requested_mode", "auto") or "auto"),
            account_id=str(body.get("account_id", "auto") or "auto"),
            model_candidates=body.get("model_candidates") if isinstance(body.get("model_candidates"), list) else [],
            session_preset=str(body.get("session_preset", "inherit") or "inherit"),
            ui_mode=str(body.get("ui_mode", "inherit") or "inherit"),
            thinking_level=str(body.get("thinking_level", "inherit") or "inherit"),
            allow_write=body.get("allow_write") if isinstance(body.get("allow_write"), list) else [],
            forbid_write=body.get("forbid_write") if isinstance(body.get("forbid_write"), list) else [],
            isolate=bool(body.get("isolate", False)),
            base_ref=str(body.get("base_ref", "HEAD") or "HEAD"),
            export_patch_only=bool(body.get("export_patch_only", False)),
            attach_files=body.get("attach_files") if isinstance(body.get("attach_files"), list) else [],
            verify_cmd=str(body.get("verify_cmd", "") or ""),
            output_dir=str(body.get("output_dir", "") or ""),
            filename=str(body.get("filename", "") or ""),
            aspect=str(body.get("aspect", "") or ""),
            style=str(body.get("style", "") or ""),
            no_text=bool(body.get("no_text", False)),
            no_manifest=bool(body.get("no_manifest", False)),
            loop_id=str(body.get("loop_id", "") or ""),
            loop_readonly=bool(body.get("loop_readonly", False)),
            worker_pid=body.get("worker_pid"),
            max_concurrent_per_account=max_concurrent,
            wait_slot_timeout_sec=wait_slot_timeout,
        )
        try:
            if wait_slot_timeout > 0:
                loop = _asyncio.get_running_loop()
                t = await loop.run_in_executor(None, lambda: s.TASK_BUS.create_task(**create_kwargs))
            else:
                t = s.TASK_BUS.create_task(**create_kwargs)
        except task_bus.AccountConcurrencyLimitError as exc:
            return JSONResponse(exc.to_payload(), status_code=429)
        return JSONResponse({"ok": True, "task": t})
    if path == "/_internal/delegate/slot":
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
        default_max = max(
            1,
            int(
                dcfg.get("max_concurrent_per_account", task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT)
                or task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT
            ),
        )
        raw_min_iv = dcfg.get("min_task_interval_sec")
        min_interval = max(
            0.0,
            float(
                raw_min_iv
                if raw_min_iv is not None
                else task_bus.TaskBus.DEFAULT_MIN_TASK_INTERVAL_SEC
            ),
        )
        if method == "GET":
            qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
            acc_q = (qs.get("account_id", [""])[0] or "").strip()
            st_slot = dict(s.TASK_BUS.get_account_concurrency_state(account_id=acc_q, max_concurrent=default_max))
            st_slot["pace_wait_sec"] = s.TASK_BUS.get_account_pacing_wait(acc_q, min_interval)
            st_slot["min_task_interval_sec"] = min_interval
            return JSONResponse(st_slot)
        body = await _read_json_body(receive)
        action = str(body.get("action", "state") or "state").strip().lower()
        tid = str(body.get("task_id", "") or "").strip()
        acc_id = str(body.get("account_id", "") or "").strip()
        max_c = max(1, int(body.get("max_concurrent") or default_max))
        if action == "acquire":
            wait_t = max(
                0.0,
                float(
                    body.get("wait_timeout_sec")
                    if body.get("wait_timeout_sec") is not None
                    else (dcfg.get("concurrency_wait_timeout_sec", 0) or 0)
                ),
            )
            if wait_t > 0:
                loop = _asyncio.get_running_loop()
                ok_s, info_s = await loop.run_in_executor(
                    None,
                    lambda: s.TASK_BUS.acquire_account_slot(
                        tid, acc_id, max_concurrent=max_c, wait_timeout_sec=wait_t
                    ),
                )
            else:
                ok_s, info_s = s.TASK_BUS.acquire_account_slot(
                    tid, acc_id, max_concurrent=max_c, wait_timeout_sec=0.0
                )
            if ok_s and isinstance(info_s, dict):
                info_s = dict(info_s)
                info_s["pace_wait_sec"] = s.TASK_BUS.get_account_pacing_wait(acc_id, min_interval)
                info_s["min_task_interval_sec"] = min_interval
            return JSONResponse(info_s, status_code=200 if ok_s else 429)
        if action == "release":
            return JSONResponse(s.TASK_BUS.release_account_slot(tid))
        st_slot = dict(s.TASK_BUS.get_account_concurrency_state(account_id=acc_id, max_concurrent=max_c))
        st_slot["pace_wait_sec"] = s.TASK_BUS.get_account_pacing_wait(acc_id, min_interval)
        st_slot["min_task_interval_sec"] = min_interval
        return JSONResponse(st_slot)
    if path == "/_internal/delegate/tab_lease" and method == "POST":
        body = await _read_json_body(receive)
        action = str(body.get("action", "list") or "list").strip().lower()
        tid = str(body.get("task_id", "") or "").strip()
        cdp_port = int(body.get("cdp_port", 0) or 0)
        if action == "claim":
            tab_id = str(body.get("tab_id", "") or "").strip()
            acc_id = str(body.get("account_id", "") or "").strip()
            ok_l, info_l = s.TASK_BUS.claim_tab_lease(tid, tab_id, cdp_port=cdp_port, account_id=acc_id)
            return JSONResponse(info_l, status_code=200 if ok_l else 409)
        if action == "release":
            released = s.TASK_BUS.release_tab_lease(tid)
            return JSONResponse({"ok": True, "task_id": tid, "released": released})
        exclude_tid = str(body.get("exclude_task_id", tid) or "").strip()
        leased = s.TASK_BUS.get_leased_tab_ids(cdp_port=cdp_port, exclude_task_id=exclude_tid)
        return JSONResponse({"ok": True, "cdp_port": cdp_port, "leased_tab_ids": leased})
    if path == "/_internal/delegate/update" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        if not tid:
            return JSONResponse({"ok": False, "error": "task_id required"}, status_code=400)
        if body.get("downgrade_reason"):
            t = s.TASK_BUS.mark_downgraded(
                tid,
                str(body["downgrade_reason"]),
                custom_message=str(body.get("downgrade_message", "") or ""),
                custom_fix_hint=str(body.get("fix_hint", "") or ""),
            )
        elif isinstance(body.get("awaiting_human"), dict):
            ah = body["awaiting_human"]
            t = s.TASK_BUS.set_awaiting_human(
                tid,
                kind=str(ah.get("kind", "approval")),
                message=str(ah.get("message", "")),
                window_hint=str(ah.get("window_hint", "")),
                page_url=str(ah.get("page_url", "")),
                account_id=str(ah.get("account_id", "")),
                grace_sec=int(ah.get("grace_sec", 120) or 120),
            )
        elif body.get("clear_awaiting_human"):
            t = s.TASK_BUS.clear_awaiting_human(tid)
        elif body.get("heartbeat"):
            s.TASK_BUS.heartbeat(tid)
            t = s.TASK_BUS.get_task(tid)
        else:
            fields = {k: v for k, v in body.items() if k != "task_id"}
            t = s.TASK_BUS.update_task(tid, **fields)
        return JSONResponse({"ok": bool(t), "task": t}, status_code=200 if t else 404)
    if path == "/_internal/delegate/report" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        t = s.TASK_BUS.report_task_done(
            tid,
            status=str(body.get("status", "completed") or "completed"),
            summary=str(body.get("summary", "") or ""),
            files_changed=body.get("files_changed") if isinstance(body.get("files_changed"), list) else [],
            commands_run=body.get("commands_run") if isinstance(body.get("commands_run"), list) else [],
            next_steps=str(body.get("next_steps", "") or ""),
            full_markdown=str(body.get("full_markdown", "") or ""),
            error=str(body.get("error", "") or ""),
            error_code=str(body.get("error_code", "") or ""),
            exit_code=body.get("exit_code"),
            images=body.get("images") if isinstance(body.get("images"), list) else None,
            videos=body.get("videos") if isinstance(body.get("videos"), list) else None,
            manifest_path=str(body.get("manifest_path", "") or ""),
            image_tool_activated=body.get("image_tool_activated") if isinstance(body.get("image_tool_activated"), bool) else None,
            tool_requested=str(body.get("tool_requested", "") or ""),
            tool_used=str(body.get("tool_used", "") or ""),
            tool_fallback_reason=str(body.get("tool_fallback_reason", "") or ""),
            artifacts=body.get("artifacts") if isinstance(body.get("artifacts"), list) else None,
            sources=body.get("sources") if isinstance(body.get("sources"), list) else None,
            **task_bus.extract_media_meta(body, include_baseline=True),
        )
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "task": t, "report": s.TASK_BUS.build_compact_report(t)})
    if path == "/_internal/delegate/media_guard":
        if method == "POST":
            body = await _read_json_body(receive)
            action = str(body.get("action", "state") or "state").strip().lower()
            engine = str(body.get("engine", "") or "").strip().lower()
            if action == "reset":
                out = s.TASK_BUS.reset_media_guard()
            elif action == "start":
                s.TASK_BUS.record_media_start(str(body.get("account_id", "") or ""), engine=engine)
                out = {"ok": True}
            elif action == "success":
                s.TASK_BUS.record_media_success(str(body.get("account_id", "") or ""), engine=engine)
                out = {"ok": True}
            elif action == "soft_failure":
                out = s.TASK_BUS.record_media_soft_failure(
                    str(body.get("reason", "soft_refusal") or "soft_refusal"),
                    threshold=int(body.get("threshold", 2) or 2),
                    breaker_sec=float(body.get("breaker_sec", 300) or 300),
                )
            else:
                dcfg = s._load_config().get("delegate", {})
                if engine == "flow":
                    out = s.TASK_BUS.get_media_guard_state(
                        account_id=str(body.get("account_id", "") or ""),
                        global_stagger_sec=float(dcfg.get("flow_media_min_global_stagger_sec", 2.0) or 2.0),
                        account_interval_sec=float(dcfg.get("flow_media_min_account_interval_sec", 4.0) or 4.0),
                        engine="flow",
                    )
                else:
                    out = s.TASK_BUS.get_media_guard_state(
                        account_id=str(body.get("account_id", "") or ""),
                        global_stagger_sec=float(dcfg.get("media_min_global_stagger_sec", 12) or 12),
                        account_interval_sec=float(dcfg.get("media_min_account_interval_sec", 25) or 25),
                        engine=engine,
                    )
            return JSONResponse(out)
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        acc_q = (qs.get("account_id", [""])[0] or "").strip()
        eng_q = (qs.get("engine", [""])[0] or "").strip().lower()
        dcfg = s._load_config().get("delegate", {})
        if eng_q == "flow":
            out = s.TASK_BUS.get_media_guard_state(
                account_id=acc_q,
                global_stagger_sec=float(dcfg.get("flow_media_min_global_stagger_sec", 2.0) or 2.0),
                account_interval_sec=float(dcfg.get("flow_media_min_account_interval_sec", 4.0) or 4.0),
                engine="flow",
            )
        else:
            out = s.TASK_BUS.get_media_guard_state(
                account_id=acc_q,
                global_stagger_sec=float(dcfg.get("media_min_global_stagger_sec", 12) or 12),
                account_interval_sec=float(dcfg.get("media_min_account_interval_sec", 25) or 25),
                engine=eng_q,
            )
        return JSONResponse(out)
    if path == "/_internal/delegate/wait" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        timeout_sec = max(0.5, min(float(body.get("timeout_sec", 25.0) or 25.0), 30.0))
        loop = _asyncio.get_running_loop()
        t = await loop.run_in_executor(None, lambda: s.TASK_BUS.wait_for_task(tid, timeout_sec=timeout_sec))
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        return JSONResponse({
            "ok": True,
            "terminal": t.get("status") in task_bus.TERMINAL_STATES,
            "task": t,
            "report": s.TASK_BUS.build_compact_report(t),
        })
    if path == "/_internal/delegate/cooldown" and method == "POST":
        body = await _read_json_body(receive)
        action = str(body.get("action", "") or "").strip().lower()
        key = str(body.get("key", "") or "").strip()
        if action == "clear":
            acc_q = str(body.get("account_id", "") or "").strip()
            if acc_q:
                cleared = s.TASK_BUS.clear_account_cooldowns(acc_q)
            elif key:
                cleared = 1 if s.TASK_BUS.clear_cooldown(key) else 0
            else:
                cleared = 0
            return JSONResponse({"ok": True, "cleared": cleared, "cooldowns": s.TASK_BUS.list_cooldowns()})
        if key and body.get("retry_after_sec"):
            entry = s.TASK_BUS.set_cooldown(key, float(body["retry_after_sec"]), str(body.get("reason", "rate_limited")))
            return JSONResponse({"ok": True, "entry": entry})
        return JSONResponse({"ok": True, "cooldowns": s.TASK_BUS.list_cooldowns()})
    if path == "/_internal/delegate/cancel" and method == "POST":
        body = await _read_json_body(receive)
        tid = str(body.get("task_id", "") or "").strip()
        t = s.TASK_BUS.report_task_done(tid, status="cancelled", error="任务已被用户取消", exit_code=1)
        return JSONResponse({"ok": bool(t), "task": t}, status_code=200 if t else 404)
    if path == "/_internal/delegate/ensure_chrome" and method == "POST":
        return await _handle_internal_delegate_ensure_chrome(receive)
    return None


async def _handle_internal_loop(
    scope: dict[str, Any], receive: Any, path: str, method: str
) -> Response | None:
    s = _srv()
    if path == "/_internal/loop/list":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        try:
            limit = max(1, min(int((qs.get("limit", ["20"])[0] or "20")), 50))
        except ValueError:
            limit = 20
        items = [loop_bus.build_compact_loop_view(lp) for lp in s.LOOP_BUS.list_loops(limit=limit)]
        return JSONResponse({"ok": True, "enabled": s._is_beta_loop_enabled(), "loops": items})
    if path == "/_internal/loop/get":
        qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
        lid = (qs.get("id", [""])[0] or "").strip()
        cwd_hint = (qs.get("cwd", [""])[0] or "").strip()
        lp = s.LOOP_BUS.find_latest_loop(cwd=cwd_hint) if lid.lower() == "last" else s.LOOP_BUS.get_loop(lid)
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/create" and method == "POST":
        if not s._is_delegate_enabled():
            return JSONResponse(
                {"ok": False, "error": "delegate_disabled", "message": "省额委派总开关已关闭，请先在控制台开启「省额委派」。"},
                status_code=403,
            )
        if not s._is_beta_loop_enabled():
            return JSONResponse(
                {"ok": False, "error": "beta_loop_disabled", "message": "Beta 双脑闭环模式未开启，请先在控制台「系统设置 -> 省额委派」开启实验开关。"},
                status_code=403,
            )
        body = await _read_json_body(receive)
        cfg_now = s._load_config()
        dcfg = cfg_now.get("delegate") if isinstance(cfg_now.get("delegate"), dict) else {}
        def_rounds = int(dcfg.get("beta_loop_max_rounds", 3) or 3)
        def_ev = int(dcfg.get("beta_loop_max_evidence_rounds", 2) if dcfg.get("beta_loop_max_evidence_rounds") is not None else 2)
        def_req_v = bool(dcfg.get("beta_loop_require_verify_exit_0", True))
        req_role = str(body.get("role_mode") or dcfg.get("beta_loop_role_mode") or "web_readonly").strip().lower()
        eff_role = req_role if req_role in loop_bus.VALID_ROLE_MODES else "web_readonly"
        lp = s.LOOP_BUS.create_loop(
            goal=str(body.get("goal", "") or ""),
            cwd=str(body.get("cwd", str(s.DEFAULT_ROOT)) or str(s.DEFAULT_ROOT)),
            host_agent=str(body.get("host_agent", "cli") or "cli"),
            verify_cmd=str(body.get("verify_cmd", "") or ""),
            require_verify_exit_0=bool(body.get("require_verify_exit_0", def_req_v)),
            auto_accept_on_pass=bool(body.get("auto_accept_on_pass", False)),
            max_rounds=int(body.get("max_rounds") or def_rounds),
            max_evidence_rounds=int(body["max_evidence_rounds"]) if body.get("max_evidence_rounds") is not None else def_ev,
            role_mode=eff_role,
            allow_write=body.get("allow_write") if isinstance(body.get("allow_write"), list) else [],
            forbid_write=body.get("forbid_write") if isinstance(body.get("forbid_write"), list) else [],
            account_id=str(body.get("account_id", "auto") or "auto"),
            model_candidates=body.get("model_candidates") if isinstance(body.get("model_candidates"), list) else [],
            baseline_git=body.get("baseline_git") if isinstance(body.get("baseline_git"), dict) else {},
        )
        s._audit("beta_loop_create", f"loop_id={lp['loop_id']} host={lp.get('host_agent')} role={eff_role} max_rounds={lp.get('max_rounds')}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/update" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        action = str(body.get("action", "") or "").strip().lower()
        if action == "waiting_web":
            lp = s.LOOP_BUS.mark_waiting_web(lid, task_id=str(body.get("task_id", "") or ""))
        elif action == "needs_human":
            lp = s.LOOP_BUS.mark_halted_needs_human(lid, task_id=str(body.get("task_id", "") or ""), reason=str(body.get("reason", "") or ""))
        elif action == "set_artifacts":
            lp = s.LOOP_BUS.set_workspace_artifacts(
                lid,
                worktree_path=str(body.get("worktree_path", "") or ""),
                isolation_branch=str(body.get("isolation_branch", "") or ""),
                patch_path=str(body.get("patch_path", "") or ""),
                last_diff_stat=str(body.get("last_diff_stat", "") or ""),
            )
        elif action == "attach_web":
            lp = s.LOOP_BUS.attach_web_step(
                lid,
                task_id=str(body.get("task_id", "") or ""),
                conversation_url=str(body.get("conversation_url", "") or ""),
                account_id=str(body.get("account_id", "") or ""),
                web_verdict=str(body.get("web_verdict", "continue") or "continue"),
                web_summary=str(body.get("web_summary", "") or ""),
                has_p0=bool(body.get("has_p0", False)),
                next_actions=body.get("next_actions") if isinstance(body.get("next_actions"), list) else [],
                need_files=body.get("need_files") if isinstance(body.get("need_files"), list) else [],
                parse_fallback=bool(body.get("parse_fallback", False)),
            )
        else:
            return JSONResponse({"ok": False, "error": f"unknown loop update action: {action}"}, status_code=400)
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/sync" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp_cur = s.LOOP_BUS.get_loop(lid)
        if not lp_cur:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        tid = str(body.get("task_id") or lp_cur.get("last_task_id") or "").strip()
        t = s.TASK_BUS.get_task(tid) if tid else None
        if not t:
            return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
        full_txt = str(t.get("summary") or "")
        rp = str(t.get("report_path") or "").strip()
        if rp and Path(rp).is_file():
            try:
                full_txt = Path(rp).read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        env = loop_bus.parse_web_loop_envelope(full_txt)
        lp = s.LOOP_BUS.attach_web_step(
            lid,
            task_id=tid,
            conversation_url=str(t.get("conversation_url") or ""),
            account_id=str(t.get("resolved_account") or t.get("account_id") or ""),
            web_verdict=env["web_verdict"],
            web_summary=env["summary"],
            has_p0=env["has_p0"],
            next_actions=env["next_actions"],
            need_files=env["need_files"],
            parse_fallback=env["parse_fallback"],
        )
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp or {})})
    if path == "/_internal/loop/record" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp = s.LOOP_BUS.record_local_outcome(
            lid,
            kind=str(body.get("kind", "round") or "round"),
            summary=str(body.get("summary", "") or ""),
            files_changed=body.get("files_changed") if isinstance(body.get("files_changed"), list) else [],
            verify_exit_code=body.get("verify_exit_code"),
            failed_checks=body.get("failed_checks"),
            error_tail=str(body.get("error_tail", "") or ""),
            local_passed=bool(body.get("local_passed", False)),
            scope_violation=str(body.get("scope_violation", "") or ""),
            patch_path=str(body.get("patch_path", "") or ""),
            last_diff_stat=str(body.get("last_diff_stat", "") or ""),
        )
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        s._audit("beta_loop_record", f"loop_id={lid} status={lp.get('status')} round={lp.get('round_index')}/{lp.get('max_rounds')}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/resume" and method == "POST":
        if not s._is_beta_loop_enabled():
            return JSONResponse(
                {"ok": False, "error": "beta_loop_disabled", "message": "Beta 双脑闭环模式已关闭。"},
                status_code=403,
            )
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        ok_r, msg_r, lp = s.LOOP_BUS.resume_loop(lid)
        if not ok_r or not lp:
            return JSONResponse({"ok": False, "error": msg_r or "resume_failed"}, status_code=400)
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    if path == "/_internal/loop/stop" and method == "POST":
        body = await _read_json_body(receive)
        lid = str(body.get("loop_id", "") or "").strip()
        lp = s.LOOP_BUS.stop_loop(lid, reason=str(body.get("reason", "user_stopped") or "user_stopped"))
        if not lp:
            return JSONResponse({"ok": False, "error": "loop_not_found"}, status_code=404)
        s._audit("beta_loop_stop", f"loop_id={lid}")
        return JSONResponse({"ok": True, "loop": lp, "view": loop_bus.build_compact_loop_view(lp)})
    return None


async def _handle_internal_request(scope: dict[str, Any], receive: Any, send: Any, path: str) -> None:
    s = _srv()
    headers = dict(scope.get("headers", []))
    if not s._is_strict_local_request(scope, headers):
        await JSONResponse({"error": "Forbidden"}, status_code=403)(scope, receive, send)
        return
    if s.BEARER_TOKEN:
        auth_val = headers.get(b"authorization", b"").decode("latin-1")
        if not hmac.compare_digest(auth_val, f"Bearer {s.BEARER_TOKEN}"):
            await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
            return
    method = scope.get("method", "GET")
    resp = await _handle_internal_clients_or_cp(scope, receive, path, method)
    if resp is None:
        resp = await _handle_internal_delegate(scope, receive, path, method)
    if resp is None:
        resp = await _handle_internal_loop(scope, receive, path, method)
    if resp is None:
        resp = s._build_clients_etag_response(headers)
    await resp(scope, receive, send)
