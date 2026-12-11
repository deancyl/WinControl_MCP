"""WinControl_MCP v0.3.0 — Universal Host-Agent Delegate CLI & Rule Installer.

Gives Antigravity, Codex, Claude Code, Cursor, and any terminal/scripted agent a
0-token-wait delegation workflow powered by Gemini Web (Mode 2A: Live MCP Duplex,
Mode 2B: Explicit Bundle Fallback with mandatory downgrade disclosure).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("WINCONTROL_CONFIG", str(BASE_DIR / "config.json")))
CHECKPOINT_DIR = BASE_DIR / ".checkpoints"
RUNTIME_DIR = BASE_DIR / ".runtime"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

import bundle_fallback
import cdp_driver
import checkpoints
import redaction
import task_bus
import worktree_iso


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def get_accounts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    accs = dcfg.get("accounts")
    if isinstance(accs, list) and accs:
        return [a for a in accs if isinstance(a, dict)]
    # Sensible default single-slot fallback so doctor/UI always have a starter entry
    return [{
        "id": "default",
        "label": "默认 Gemini 账号",
        "browser_mode": "managed_profile",
        "cdp_port": 9222,
        "authuser": 0,
        "devmode_enabled": False,
        "app_mention": "WinControl",
        "user_data_dir": str(cdp_driver.default_profiles_dir() / "default"),
    }]


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class GatewayClient:
    """Loopback HTTP client talking to WinControl server.py `/_internal/delegate/*` (bypasses system proxy)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        host = str(cfg.get("bind_host", "127.0.0.1") or "127.0.0.1")
        port = int(cfg.get("bind_port", 8767) or 8767)
        self.base_url = f"http://{host}:{port}"
        self.token = str(cfg.get("bearer_token", "") or "")

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 10.0) -> tuple[bool, Any]:
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return True, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as he:
            try:
                err_raw = he.read().decode("utf-8", errors="replace")
                return False, json.loads(err_raw)
            except Exception:
                return False, {"error": f"HTTP {he.code}: {he.reason}"}
        except Exception as exc:
            return False, {"error": str(exc)}

    def health(self) -> tuple[bool, dict[str, Any]]:
        ok, res = self._req("GET", "/health", timeout=2.5)
        return ok, res if isinstance(res, dict) else {}

    def create_task(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/create", payload, timeout=8.0)

    def update_task(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/update", payload, timeout=8.0)

    def report_done(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/report", payload, timeout=8.0)

    def get_task(self, task_id: str) -> tuple[bool, Any]:
        q = urllib.parse.quote(task_id)
        return self._req("GET", f"/_internal/delegate/task?id={q}", timeout=6.0)

    def list_tasks(self) -> tuple[bool, Any]:
        return self._req("GET", "/_internal/delegate/tasks", timeout=6.0)

    def wait_once(self, task_id: str, timeout_sec: float = 20.0) -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/wait", {"task_id": task_id, "timeout_sec": timeout_sec}, timeout=timeout_sec + 5.0)

    def set_cooldown(self, key: str, retry_after_sec: float, reason: str = "rate_limited") -> tuple[bool, Any]:
        return self._req("POST", "/_internal/delegate/cooldown", {"key": key, "retry_after_sec": retry_after_sec, "reason": reason}, timeout=5.0)

    def list_cooldowns(self) -> dict[str, Any]:
        ok, res = self._req("POST", "/_internal/delegate/cooldown", {}, timeout=5.0)
        return res.get("cooldowns", {}) if ok and isinstance(res, dict) else {}


def check_tunnel_online(cfg: dict[str, Any]) -> tuple[bool, str]:
    pub = str(cfg.get("public_url", "") or "").strip().rstrip("/")
    if not pub:
        return False, "config.json 未配置 public_url"
    try:
        req = urllib.request.Request(
            f"{pub}/health",
            method="GET",
            headers={"User-Agent": "WinControl-Doctor/0.3.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            if resp.status == 200:
                return True, pub
            return False, f"公网 /health 返回 HTTP {resp.status}"
    except Exception as exc:
        return False, f"公网隧道不可达 ({exc})"


def select_account_and_mode(
    cfg: dict[str, Any],
    *,
    requested_mode: str,
    requested_account: str,
    cooldowns: dict[str, Any],
    tunnel_online: bool,
) -> tuple[dict[str, Any] | None, str, str, str]:
    """Choose best account and execution_mode (`mcp_duplex` or `bundle_fallback`).

    Returns: (account_dict, execution_mode, downgrade_reason, fix_hint)
    """
    accounts = get_accounts(cfg)
    public_url = str(cfg.get("public_url", "") or "").strip()

    # Filter by explicit account if specified
    pool = accounts
    if requested_account and requested_account != "auto":
        pool = [
            a for a in accounts
            if str(a.get("id", "")).lower() == requested_account.lower()
            or str(a.get("label", "")).lower() == requested_account.lower()
        ]
        if not pool:
            return None, "failed", "account_not_found", f"未找到账号 '{requested_account}'，请运行 `wincontrol doctor` 查看已配置账号。"

    evaluated = []
    for a in pool:
        acc_id = str(a.get("id", "default"))
        cd_rem = int((cooldowns.get(f"account:{acc_id}") or {}).get("remaining_sec", 0) or 0)
        readiness = cdp_driver.probe_account_readiness(a, tunnel_online=tunnel_online, public_url=public_url)
        evaluated.append((a, readiness, cd_rem))

    # 1. If user explicitly requested bundle mode
    if requested_mode == "bundle":
        avail = [x for x in evaluated if x[2] == 0] or evaluated
        return avail[0][0], "bundle_fallback", "", ""

    # 2. Try to pick a non-cooled MCP-ready account
    mcp_ready_avail = [x for x in evaluated if x[1]["mcp_ready"] and x[2] == 0]
    if mcp_ready_avail:
        return mcp_ready_avail[0][0], "mcp_duplex", "", ""

    # 3. Determine exact downgrade reason (No Silent Fallback)
    mcp_ready_cooled = [x for x in evaluated if x[1]["mcp_ready"] and x[2] > 0]
    non_cooled = [x for x in evaluated if x[2] == 0]

    if mcp_ready_cooled and non_cooled:
        reason = "account_rate_limited_fallback"
        chosen = non_cooled[0][0]
    elif mcp_ready_cooled and not non_cooled:
        # All accounts are rate-limited
        min_cd = min(x[2] for x in mcp_ready_cooled)
        return None, "rate_limited", "rate_limited", f"所有可用账号均在限流冷却中，请约 {min_cd} 秒后重试。"
    else:
        chosen, rd, _ = (non_cooled[0] if non_cooled else evaluated[0])
        reason = rd["downgrade_reason"] or "devmode_unavailable"

    _, fix_hint = task_bus.DOWNGRADE_REASONS.get(reason, ("", "请运行 `wincontrol doctor` 检查配置。"))
    if requested_mode == "mcp":
        return chosen, "blocked_mcp", reason, fix_hint
    return chosen, "bundle_fallback", reason, fix_hint


def _print_result(data: dict[str, Any], fmt: str = "json") -> None:
    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        status = data.get("status", "unknown")
        mode = data.get("execution_mode", "-")
        print(f"[{status}] task={data.get('task_id', '-')} mode={mode} exit={data.get('exit_code', 0)}")
        if data.get("downgraded"):
            print(f"NOTICE (已降级): {data.get('downgrade_message', '')}")
            print(f"修复建议: {data.get('fix_hint', '')}")
        if data.get("summary"):
            print(data["summary"])
        if data.get("error"):
            print(f"Error: {data['error']}")
        if data.get("report_path"):
            print(f"Report: {data['report_path']}")


def _execute_worker_task(args: argparse.Namespace, task_id: str, cfg: dict[str, Any], gw: GatewayClient) -> int:
    """Run the actual delegation workflow (either inline or inside a detached worker)."""
    redactor = redaction.SecretRedactor.from_config(cfg)
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    human_grace_sec = int(dcfg.get("human_grace_sec", 120) or 120)
    chrome_path = str(dcfg.get("chrome_path", "") or "")
    allowed_roots = [Path(p).resolve() for p in cfg.get("allowed_roots", [str(BASE_DIR)])]

    ok_t, t_res = gw.get_task(task_id)
    if not ok_t or not isinstance(t_res, dict) or not t_res.get("task"):
        return 1
    task = t_res["task"]

    tunnel_ok, _ = check_tunnel_online(cfg)
    cooldowns = gw.list_cooldowns()
    acc, exec_mode, dg_reason, dg_fix = select_account_and_mode(
        cfg,
        requested_mode=task.get("requested_mode", "auto"),
        requested_account=task.get("account_id", "auto"),
        cooldowns=cooldowns,
        tunnel_online=tunnel_ok,
    )

    if exec_mode == "rate_limited":
        gw.report_done({"task_id": task_id, "status": "rate_limited", "error": dg_fix, "exit_code": 15})
        return 15
    if exec_mode in ("failed", "blocked_mcp") or acc is None:
        msg = f"强制 --mode mcp 前提未满足 ({dg_reason})：{dg_fix}" if exec_mode == "blocked_mcp" else dg_fix
        gw.report_done({"task_id": task_id, "status": "failed", "error": msg, "exit_code": 2})
        return 2

    acc_id = str(acc.get("id", "default"))
    gw.update_task({"task_id": task_id, "resolved_account": acc_id, "execution_mode": exec_mode, "status": "dispatched"})

    # Explicit downgrade notification (No Silent Fallback)
    if exec_mode == "bundle_fallback" and dg_reason:
        gw.update_task({"task_id": task_id, "downgrade_reason": dg_reason, "fix_hint": dg_fix})
        default_msg, _ = task_bus.DOWNGRADE_REASONS.get(dg_reason, (f"已降级为打包模式 ({dg_reason})", ""))
        sys.stderr.write(f"[wincontrol] NOTICE: downgraded to bundle_fallback (reason={dg_reason}) — {default_msg}\n")
        sys.stderr.flush()

    # Optional external git worktree isolation
    wt_info: worktree_iso.WorktreeInfo | None = None
    effective_cwd = Path(task.get("cwd", str(BASE_DIR))).resolve()
    if task.get("isolate"):
        try:
            wt_info = worktree_iso.create_isolated_worktree(
                effective_cwd, task_id, base_ref=task.get("base_ref", "HEAD")
            )
            effective_cwd = wt_info.worktree_path
            gw.update_task({
                "task_id": task_id,
                "effective_cwd": str(effective_cwd),
                "worktree_path": str(effective_cwd),
                "isolation_branch": wt_info.branch_name,
            })
        except Exception as exc:
            gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
            return 1

    try:
        # Ensure Chrome CDP is running for this account
        ok_ch, ch_msg = cdp_driver.launch_account_chrome(acc, chrome_path=chrome_path, visible=False)
        if not ok_ch:
            raise RuntimeError(ch_msg)

        port = int(acc.get("cdp_port", 9222) or 9222)
        authuser = acc.get("authuser")
        tab = cdp_driver.open_or_reuse_gemini_tab(port, authuser, new_chat=True)
        ws_url = str(tab["webSocketDebuggerUrl"])

        # Validate user attachments
        validated_attaches = cdp_driver.validate_attach_files(
            list(task.get("attach_files") or []),
            allowed_roots=allowed_roots + ([effective_cwd] if wt_info else []),
            app_dir=BASE_DIR,
            redactor=redactor,
            attach_any=bool(getattr(args, "attach_any", False)),
        )

        nonce = uuid.uuid4().hex[:10]
        start_tag, end_tag = cdp_driver.result_delimiters(nonce)
        model_cands = list(task.get("model_candidates") or dcfg.get("default_model_candidates") or ["Neon", "Hydrogen", "Auto"])

        if exec_mode == "mcp_duplex":
            mention = str(acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
            web_prompt = (
                f"@{mention} 请调用 `win_get_pending_task(task_id=\"{task_id}\")` 获取完整委派任务指令与工作区约束，"
                f"在工作区 `{effective_cwd}` 内自主使用 WinControl 工具完成任务后，调用 "
                f"`win_report_task_done(task_id=\"{task_id}\", status=\"completed\", summary=..., files_changed=[...])` 提交结果。"
                f"同时在最终回复末尾用纯文本标记 {start_tag} 与 {end_tag} 包裹精简总结作为兜底。"
            )
            all_attaches = validated_attaches
        else:
            # Mode 2B: Explicit Bundle Fallback
            ctx_files = list(getattr(args, "context_file", None) or [])
            bundle_path, n_files, n_red = bundle_fallback.build_sanitized_context_bundle(
                cwd=effective_cwd,
                task_id=task_id,
                context_files=ctx_files,
                redactor=redactor,
                out_dir=RUNTIME_DIR / "bundles",
            )
            all_attaches = [bundle_path, *validated_attaches]
            web_prompt = (
                f"你正在以 WinControl 本地打包降级模式执行委派任务（task_id={task_id}，已附带脱敏上下文包，含 {n_files} 个文件）。\n"
                f"任务要求：\n{task.get('prompt', '')}\n\n"
                f"输出规范：\n"
                f"1. 请在回复末尾用纯文本标记 {start_tag} 与 {end_tag} 包裹你的最终结论摘要。\n"
                f"2. 如果需要修改或新建本地文件，请在回复中使用如下格式包裹完整文件内容：\n"
                f"<<<WINCONTROL_FILE path=\"相对路径\">>>\n文件内容\n<<<END_WINCONTROL_FILE>>>\n"
                f"3. 严禁在待写入文件中输出 `[REDACTED` 占位符。"
            )

        def _poll_external_done() -> dict[str, Any] | None:
            if exec_mode != "mcp_duplex":
                return None
            ok_g, res_g = gw.get_task(task_id)
            if ok_g and isinstance(res_g, dict):
                t_now = res_g.get("task") or {}
                if t_now.get("status") in task_bus.TERMINAL_STATES:
                    return t_now
            return None

        def _on_human(kind: str, message: str, page_url: str) -> None:
            gw.update_task({
                "task_id": task_id,
                "awaiting_human": {
                    "kind": kind,
                    "message": message,
                    "window_hint": "Gemini",
                    "page_url": page_url,
                    "account_id": acc_id,
                    "grace_sec": human_grace_sec,
                },
            })

        def _on_human_resolved() -> None:
            gw.update_task({"task_id": task_id, "clear_awaiting_human": True})

        def _on_heartbeat() -> None:
            gw.update_task({"task_id": task_id, "heartbeat": True})

        turn = cdp_driver.run_gemini_web_turn(
            ws_url=ws_url,
            prompt=web_prompt,
            nonce=nonce,
            model_candidates=model_cands,
            attach_files=all_attaches,
            timeout_sec=float(getattr(args, "max_wait_sec", 240) or 240),
            human_grace_sec=float(human_grace_sec),
            poll_external_done=_poll_external_done,
            on_awaiting_human=_on_human,
            on_human_resolved=_on_human_resolved,
            on_heartbeat=_on_heartbeat,
        )

        if turn.get("resolved_model"):
            gw.update_task({"task_id": task_id, "resolved_model": turn["resolved_model"]})

        if turn.get("status") == "rate_limited":
            retry_after = int(turn.get("retry_after_sec", 300) or 300)
            gw.set_cooldown(f"account:{acc_id}", retry_after, "rate_limited")
            gw.report_done({"task_id": task_id, "status": "rate_limited", "error": turn.get("error", ""), "exit_code": 15})
            return 15

        if turn.get("status") == "needs_human":
            gw.report_done({"task_id": task_id, "status": "needs_human", "error": turn.get("error", ""), "exit_code": 4})
            return 4

        if turn.get("status") != "completed":
            raise RuntimeError(turn.get("error", "委派执行失败"))

        files_changed: list[str] = []
        if exec_mode == "bundle_fallback":
            raw_reply = str(turn.get("raw_reply") or turn.get("reply") or "")
            blocks = bundle_fallback.parse_file_blocks(raw_reply)
            if blocks:
                cp_store = checkpoints.CheckpointStore(CHECKPOINT_DIR)
                live_cfg = load_config()
                apply_res = bundle_fallback.apply_bundle_changes_safely(
                    file_blocks=blocks,
                    cwd=effective_cwd,
                    checkpoint_store=cp_store,
                    allow_write=task.get("allow_write", []),
                    forbid_write=task.get("forbid_write", []),
                    verify_cmd=task.get("verify_cmd", ""),
                    writes_paused=bool(live_cfg.get("writes_paused", False)),
                    security_profile=str(live_cfg.get("security_profile", "L1") or "L1"),
                )
                if not apply_res.get("ok"):
                    raise RuntimeError(str(apply_res.get("error", "打包模式落盘失败")))
                files_changed = list(apply_res.get("files_changed") or [])

        # Finalize isolated worktree if enabled
        if wt_info is not None:
            wt_res = worktree_iso.finalize_worktree(
                wt_info,
                task_id=task_id,
                export_patch_only=bool(task.get("export_patch_only", False)),
                reports_dir=RUNTIME_DIR / "reports",
            )
            gw.update_task({
                "task_id": task_id,
                "isolation_branch": wt_res.get("isolation_branch", ""),
                "commit_sha": wt_res.get("commit_sha", ""),
                "cherry_pick_cmd": wt_res.get("cherry_pick_cmd", ""),
                "patch_path": wt_res.get("patch_path", ""),
            })
            wt_info = None

        if not turn.get("external_closed"):
            gw.report_done({
                "task_id": task_id,
                "status": "completed",
                "summary": str(turn.get("reply", "")),
                "full_markdown": str(turn.get("raw_reply") or turn.get("reply") or ""),
                "files_changed": files_changed,
                "exit_code": 0,
            })
        return 0
    except Exception as exc:
        patch_saved = ""
        if wt_info is not None:
            try:
                patch_saved = worktree_iso.abort_and_preserve_patch(wt_info, task_id, RUNTIME_DIR / "reports")
            except Exception:
                pass
        if patch_saved:
            gw.update_task({"task_id": task_id, "patch_path": patch_saved})
        gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
        return 1


def cmd_delegate(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    ok_h, _ = gw.health()
    if not ok_h:
        res = {
            "ok": False,
            "status": "failed",
            "exit_code": 1,
            "error": "WinControl MCP 本地网关未运行，请先启动 WinControl 服务。",
        }
        _print_result(res, args.format)
        return 1

    prompt = (args.task or "").strip()
    if args.task_file:
        prompt = Path(args.task_file).read_text(encoding="utf-8").strip()
    if not prompt:
        res = {"ok": False, "status": "failed", "exit_code": 2, "error": "必须提供 --task 或 --task-file"}
        _print_result(res, args.format)
        return 2

    model_cands = [x.strip() for x in (args.model or "").split(",") if x.strip()]
    ok_c, c_res = gw.create_task({
        "prompt": prompt,
        "cwd": str(Path(args.cwd or os.getcwd()).resolve()),
        "host_agent": args.host_agent or "cli",
        "requested_mode": args.mode or "auto",
        "account_id": args.account or "auto",
        "model_candidates": model_cands,
        "ui_mode": args.ui_mode or "auto",
        "allow_write": list(args.allow_write or []),
        "forbid_write": list(args.forbid_write or []),
        "isolate": bool(args.isolate),
        "base_ref": args.base_ref or "HEAD",
        "export_patch_only": bool(args.export_patch_only),
        "attach_files": list(args.attach or []),
        "verify_cmd": args.verify or "",
        "worker_pid": os.getpid(),
    })
    if not ok_c or not isinstance(c_res, dict) or not c_res.get("task"):
        err_code = str(c_res.get("error", "") or "") if isinstance(c_res, dict) else ""
        err_msg = (c_res.get("message") or err_code or str(c_res)) if isinstance(c_res, dict) else str(c_res)
        exit_c = 2 if err_code == "delegate_disabled" else 1
        _print_result(
            {"ok": False, "status": "failed", "exit_code": exit_c, "error_code": err_code, "error": err_msg},
            args.format,
        )
        return exit_c

    task_id = c_res["task"]["task_id"]

    if args.detach:
        worker_cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "_worker",
            "--task-id",
            task_id,
            "--max-wait-sec",
            str(args.max_wait_sec),
        ]
        if args.attach_any:
            worker_cmd.append("--attach-any")
        for cf in (args.context_file or []):
            worker_cmd.extend(["--context-file", cf])
        proc = subprocess.Popen(
            worker_cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            close_fds=True,
        )
        gw.update_task({"task_id": task_id, "worker_pid": proc.pid})
        out = {
            "ok": True,
            "detached": True,
            "task_id": task_id,
            "worker_pid": proc.pid,
            "next": f"wincontrol wait {task_id} --format json",
        }
        _print_result(out, args.format)
        return 0

    rc = _execute_worker_task(args, task_id, cfg, gw)
    ok_g, g_res = gw.get_task(task_id)
    report = (g_res.get("report") if ok_g and isinstance(g_res, dict) else None) or {
        "ok": rc == 0,
        "task_id": task_id,
        "exit_code": rc,
    }
    _print_result(report, args.format)
    return int(report.get("exit_code", rc))


def cmd_worker(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    return _execute_worker_task(args, args.task_id, cfg, gw)


def cmd_wait(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    deadline = time.time() + max(5.0, float(args.max_wait_sec or 300))
    last_report: dict[str, Any] = {"ok": False, "task_id": args.task_id, "status": "timeout", "exit_code": 1}
    while time.time() < deadline:
        rem = min(20.0, max(1.0, deadline - time.time()))
        ok_w, w_res = gw.wait_once(args.task_id, timeout_sec=rem)
        if not ok_w:
            last_report = {"ok": False, "task_id": args.task_id, "status": "failed", "exit_code": 1, "error": str(w_res)}
            break
        if isinstance(w_res, dict) and w_res.get("report"):
            last_report = w_res["report"]
            if w_res.get("terminal"):
                break
    if last_report.get("downgraded"):
        sys.stderr.write(
            f"[wincontrol] NOTICE: downgraded to bundle_fallback "
            f"(reason={last_report.get('downgrade_reason', '')}) — {last_report.get('downgrade_message', '')}\n"
        )
    _print_result(last_report, args.format)
    return int(last_report.get("exit_code", 0 if last_report.get("ok") else 1))


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    ok, res = gw.list_tasks()
    if not ok:
        _print_result({"ok": False, "error": str(res)}, args.format)
        return 1
    _print_result(res, args.format)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    gw = GatewayClient(cfg)
    gw_ok, gw_info = gw.health()
    tunnel_ok, tunnel_detail = check_tunnel_online(cfg)
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    chrome_exe = cdp_driver.find_chrome_executable(str(dcfg.get("chrome_path", "") or ""))
    cooldowns = gw.list_cooldowns() if gw_ok else {}

    accounts_report = []
    for acc in get_accounts(cfg):
        rd = cdp_driver.probe_account_readiness(
            acc, tunnel_online=tunnel_ok, public_url=str(cfg.get("public_url", "") or "")
        )
        acc_id = rd["account_id"]
        rd["cooldown_remaining_sec"] = int((cooldowns.get(f"account:{acc_id}") or {}).get("remaining_sec", 0) or 0)
        if rd["downgrade_reason"]:
            _, rd["fix_hint"] = task_bus.DOWNGRADE_REASONS.get(rd["downgrade_reason"], ("", ""))
        accounts_report.append(rd)

    report = {
        "ok": gw_ok and bool(chrome_exe),
        "version": "0.3.0",
        "gateway": {"online": gw_ok, "url": gw.base_url, "info": gw_info},
        "tunnel": {"online": tunnel_ok, "detail": tunnel_detail},
        "chrome": {"found": bool(chrome_exe), "path": chrome_exe},
        "accounts": accounts_report,
    }
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== WinControl_MCP v0.3.0 Doctor ===")
        print(f"[{'PASS' if gw_ok else 'FAIL'}] 本地网关: {gw.base_url}")
        print(f"[{'PASS' if tunnel_ok else 'WARN'}] 公网隧道: {tunnel_detail}")
        print(f"[{'PASS' if chrome_exe else 'FAIL'}] 本机浏览器: {chrome_exe or '未找到 Chrome/Edge'}")
        for a in accounts_report:
            badge = "MCP 双工就绪" if a["mcp_ready"] else f"仅打包降级 ({a['downgrade_reason']})"
            cdp_tag = "CDP在线" if a["cdp_reachable"] else "CDP未启动"
            print(f"  - 账号 [{a['account_id']}] ({a['label']}): {badge} | {cdp_tag} (:{a['cdp_port']}) | DevMode: {a['devmode_url']}")
            if a.get("fix_hint"):
                print(f"      修复建议: {a['fix_hint']}")
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Host-Agent Rule Installer (Antigravity & Codex First-Class Support)
# ---------------------------------------------------------------------------
def _render_rule(agent: str, cli_bat: Path, scope: str = "project") -> str:
    cli_str = str(cli_bat)
    if agent == "antigravity" and scope == "global":
        return f"""---
name: wincontrol-delegate
description: >-
  通过本机 WinControl v0.3.0 将重度任务（跨多文件代码审查、深度架构分析、长文档/PDF/截图分析、大规模隔离改造）
  0-Token-Wait 委派给 Gemini Web 独立额度执行。当用户明确提到「省额委派」「委派给 Gemini」「用 wincontrol」或面对重度长任务时激活。
---
# WinControl v0.3.0 省额委派技能 (Antigravity 全局 Skill)

## 何时触发（明确指令 + 克制自动）
1. **明确指令必触发**：用户提到「省额委派」「委派给 Gemini」「交给 Gemini 做」「wincontrol」等指令时，立即按下方流程派单。
2. **重度任务自动建议/调用**：面对跨 5+ 文件深度阅读/代码审查、长文档/图片视觉分析、大规模重构（搭配 `--isolate`）时使用；简单 1~2 步本地查找或单行修改保留在 Antigravity 原生完成。
3. **免重启秒停纪律**：若执行命令返回 HTTP `403` 或 `delegate_disabled`（说明用户在 WinControl 控制台关闭了「省额委派模式」总开关），**立即停止委派并直接回归本地原生处理，严禁重试或要求重启客户端**。

## 标准调用范式（利用 `run_command` 后台自动唤醒，严禁循环轮询）
1. 将较长任务写入临时文件（如 `task.md`），规避 Windows PowerShell 引号转义问题。
2. 执行单次命令（`WaitMsBeforeAsync=10000`，由宿主后台自动唤醒，等待期间 0 Token）：
```powershell
& "{cli_str}" delegate --host-agent antigravity --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json
```
3. 改造型任务推荐加 `--isolate`（外部 `git worktree` 隔离，完成后按返回的 `cherry_pick_cmd` 合入）或 `--allow-write "src/**"`.
4. **显式降级告知纪律**：若返回 JSON 中 `"downgraded": true`，必须将 `downgrade_reason`、`downgrade_message` 与 `fix_hint` 如实告知用户，绝不隐瞒。
5. **退出码处理**：`0`=成功（只读 `summary` 或按需读 `report_path`）；`4`=`needs_human`（提示用户在 WinControl 控制台点「一键置顶浏览器窗口」完成 Allow/登录）；`15`=`rate_limited`（尊重 `retry_after_sec`）。
"""

    if agent == "antigravity":
        return f"""---
trigger: model_decision
description: WinControl v0.3.0 省额委派规则：当用户要求省额委派/交给 Gemini 或遇重度多文件任务时，通过 wincontrol CLI 派单至 Gemini Web。
---
# WinControl v0.3.0 省 Token 双工委派规则 (Antigravity 项目级)

## 触发与免重启秒停纪律
- **明确指令必触发**：用户提到「省额委派」「委派给 Gemini」「用 wincontrol」时立即调用。
- **重度任务按需触发**：跨多文件深度代码审查、架构评估、长文档/PDF/图片视觉分析、大规模隔离改造（`--isolate`）；简单 1~2 步本地改动保留在原生执行。
- **免重启秒停**：若命令返回 `403` / `delegate_disabled`（用户在控制台关掉了总开关），立即停止委派并回归本地处理，严禁重试。

## 推荐调用范式（利用 `run_command` 后台自动唤醒，严禁循环轮询）
1. 将较长任务写入临时文件（如 `task.md`），避免 Windows PowerShell 引号转义问题。
2. 执行单次同步命令（配合 `WaitMsBeforeAsync=10000`）：
```powershell
& "{cli_str}" delegate --host-agent antigravity --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json
```
3. 代码改造型任务建议追加 `--isolate` 或 `--allow-write "src/**"`.
4. **显式降级告知纪律**：若返回 JSON 中 `"downgraded": true`，**必须**将 `downgrade_reason`、`downgrade_message` 与 `fix_hint` 如实转告用户，绝不隐瞒降级。
5. **退出码处理**：`0`=成功；`4`=`needs_human`（提示用户在 WinControl 托盘点「一键置顶浏览器窗口」完成 Allow/登录）；`15`=`rate_limited`（尊重 `retry_after_sec`）。
"""

    if agent == "codex":
        return f"""<!-- WINCONTROL-DELEGATE:START -->
## WinControl v0.3.0 Gemini Web Delegation (Codex CLI)

You can offload heavy repo analysis, multimodal inspection (`--attach`), or isolated refactoring (`--isolate`) to Gemini Web via WinControl with **0 host tokens spent waiting** (trigger immediately when the user mentions `wincontrol` / `省额委派` / `委派给 Gemini`, or for large multi-file tasks):

```powershell
# PowerShell-safe invocation (write long prompts to a UTF-8 file first)
& "{cli_str}" delegate --host-agent codex --cwd "<repo_path>" --task-file "<task.md>" --mode auto --isolate --format json
```

- **Instant kill-switch respect**: If the gateway returns `403` / `delegate_disabled` (master switch turned OFF in WinControl), immediately stop delegating and handle the task locally without retrying.
- For async fan-out, pass `--detach` (returns `task_id`), then block with `& "{cli_str}" wait <task_id> --format json`.
- **Mandatory downgrade transparency**: If the JSON response has `"downgraded": true`, report `downgrade_reason` and `fix_hint` clearly to the user.
- Exit codes: `0` = completed (`<= 3 KiB` JSON report), `4` = `needs_human` (approval/login needed in browser), `15` = `rate_limited`.
<!-- WINCONTROL-DELEGATE:END -->
"""

    return f"""<!-- WINCONTROL-DELEGATE:START -->
## WinControl v0.3.0 Universal Gemini Web Delegation ({agent})

Offload heavy code review, document/image analysis (`--attach`), or isolated edits (`--isolate`) to Gemini Web at 0 host wait tokens (trigger when the user asks for `wincontrol` / `省额委派` / Gemini delegation, or for large multi-file work):

```powershell
& "{cli_str}" delegate --host-agent {agent} --cwd "<workspace>" --task-file "<task.md>" --mode auto --format json
```

- If the gateway returns `403` / `delegate_disabled`, immediately fall back to normal local execution without retrying.
- Always surface `"downgraded": true`, `downgrade_reason`, and `fix_hint` to the user if fallback occurred.
- Exit codes: `0` success, `4` needs human approval/login, `15` rate limited.
<!-- WINCONTROL-DELEGATE:END -->
"""


def global_rule_target(agent: str) -> tuple[Path, Path] | None:
    """Return (target_dir, rule_path) for global machine-wide installation, or None if agent is project-only."""
    home = Path.home()
    ag = (agent or "").strip().lower()
    if ag == "antigravity":
        tdir = home / ".gemini" / "config" / "skills" / "wincontrol-delegate"
        return tdir, tdir / "SKILL.md"
    if ag == "codex":
        tdir = home / ".codex"
        return tdir, tdir / "AGENTS.md"
    if ag == "claude":
        tdir = home / ".claude"
        return tdir, tdir / "CLAUDE.md"
    return None


def _rule_file_for_agent(agent: str, target_dir: Path, scope: str = "project") -> Path:
    ag = (agent or "").strip().lower()
    if scope == "global":
        gt = global_rule_target(ag)
        if gt is not None:
            return gt[1]
    if ag == "antigravity":
        return target_dir / ".agent" / "rules" / "wincontrol-delegate.md"
    if ag == "cursor":
        return target_dir / ".cursor" / "rules" / "wincontrol-delegate.mdc"
    if ag == "codex":
        return target_dir / "AGENTS.md"
    if ag == "claude":
        return target_dir / "CLAUDE.md"
    return target_dir / "WINCONTROL_DELEGATE.md"


def _is_rule_file_valid(agent: str, path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    if agent in ("codex", "claude", "generic"):
        return "<!-- WINCONTROL-DELEGATE:START -->" in txt and "wincontrol" in txt.lower()
    return "wincontrol" in txt.lower() and "delegate" in txt.lower()


def _save_config_atomic(cfg: dict[str, Any]) -> None:
    if not CONFIG_PATH.parent.exists():
        return
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def _record_connected_host(agent: str, target_dir: Path, rule_path: Path, scope: str = "project") -> None:
    if not CONFIG_PATH.is_file():
        return
    try:
        cfg = load_config()
        dcfg = cfg.setdefault("delegate", {})
        hosts = dcfg.setdefault("connected_hosts", [])
        norm_target = str(target_dir.resolve())
        norm_rule = str(rule_path.resolve())
        hosts = [
            h for h in hosts
            if not (isinstance(h, dict) and str(h.get("agent", "")).lower() == agent and str(h.get("target_dir", "")).lower() == norm_target.lower())
        ]
        hosts.append({
            "agent": agent,
            "scope": scope,
            "target_dir": norm_target,
            "rule_path": norm_rule,
            "installed_at": time.time(),
        })
        dcfg["connected_hosts"] = hosts
        _save_config_atomic(cfg)
    except Exception:
        pass


def scan_connected_hosts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Return real-time disk-verified list of connected host-agent rule integrations (global + project)."""
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    registered = dcfg.get("connected_hosts") if isinstance(dcfg.get("connected_hosts"), list) else []

    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for item in registered:
        if not isinstance(item, dict):
            continue
        ag = str(item.get("agent", "")).strip().lower()
        tdir = str(item.get("target_dir", "")).strip()
        rpath = str(item.get("rule_path", "")).strip()
        scope = str(item.get("scope", "")).strip().lower() or "project"
        if not ag or not tdir:
            continue
        rp = Path(rpath) if rpath else _rule_file_for_agent(ag, Path(tdir), scope=scope)
        valid = _is_rule_file_valid(ag, rp)
        seen[(ag, tdir.lower())] = {
            "agent": ag,
            "scope": scope,
            "target_dir": tdir,
            "rule_path": str(rp),
            "valid": valid,
            "status_text": "规则有效" if valid else "规则文件丢失或已失效",
            "installed_at": float(item.get("installed_at", 0) or 0),
        }

    # Auto-discover live global integrations on disk
    for ag in ("antigravity", "codex", "claude"):
        gt = global_rule_target(ag)
        if gt is None:
            continue
        g_tdir, g_rp = gt
        key = (ag, str(g_tdir.resolve()).lower())
        if key not in seen and _is_rule_file_valid(ag, g_rp):
            seen[key] = {
                "agent": ag,
                "scope": "global",
                "target_dir": str(g_tdir.resolve()),
                "rule_path": str(g_rp.resolve()),
                "valid": True,
                "status_text": "规则有效 (全局自动发现)",
                "installed_at": g_rp.stat().st_mtime,
            }

    for root_str in (cfg.get("allowed_roots") or []):
        root_p = Path(str(root_str))
        if not root_p.is_dir():
            continue
        for ag in ("antigravity", "codex", "claude", "cursor"):
            rp = _rule_file_for_agent(ag, root_p, scope="project")
            key = (ag, str(root_p.resolve()).lower())
            if key not in seen and _is_rule_file_valid(ag, rp):
                seen[key] = {
                    "agent": ag,
                    "scope": "project",
                    "target_dir": str(root_p.resolve()),
                    "rule_path": str(rp),
                    "valid": True,
                    "status_text": "规则有效 (自动发现)",
                    "installed_at": rp.stat().st_mtime,
                }

    return sorted(seen.values(), key=lambda x: (not x["valid"], x.get("scope") != "global", x["agent"], x["target_dir"]))


def remove_host_rule(agent: str, target_dir: str | Path, scope: str = "project") -> dict[str, Any]:
    """Safely uninstall a host-agent rule without clobbering unrelated AGENTS.md/CLAUDE.md text."""
    ag = (agent or "").strip().lower()
    sc = (scope or "project").strip().lower()
    if sc == "global":
        gt = global_rule_target(ag)
        if gt is not None:
            tdir, rp = gt[0].resolve(), gt[1].resolve()
        else:
            tdir = Path(target_dir).resolve()
            rp = _rule_file_for_agent(ag, tdir, scope=sc)
    else:
        tdir = Path(target_dir).resolve()
        rp = _rule_file_for_agent(ag, tdir, scope=sc)
    removed_file = False

    if rp.is_file():
        if ag in ("antigravity", "cursor"):
            rp.unlink(missing_ok=True)
            removed_file = True
            # Clean empty global skill folder if nothing else inside
            if ag == "antigravity" and rp.name == "SKILL.md" and rp.parent.name == "wincontrol-delegate":
                try:
                    if not any(rp.parent.iterdir()):
                        rp.parent.rmdir()
                except Exception:
                    pass
        else:
            old = rp.read_text(encoding="utf-8", errors="replace")
            start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
            s = old.find(start_m)
            e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
            if s != -1 and e_pos != -1:
                e = e_pos + len(end_m)
                cleaned = (old[:s].rstrip() + "\n\n" + old[e:].lstrip()).strip()
                if cleaned:
                    rp.write_text(cleaned + "\n", encoding="utf-8")
                else:
                    rp.unlink(missing_ok=True)
                removed_file = True

    if CONFIG_PATH.is_file():
        try:
            cfg = load_config()
            dcfg = cfg.setdefault("delegate", {})
            hosts = dcfg.get("connected_hosts")
            if isinstance(hosts, list):
                dcfg["connected_hosts"] = [
                    h for h in hosts
                    if not (isinstance(h, dict) and str(h.get("agent", "")).lower() == ag and str(h.get("target_dir", "")).lower() == str(tdir).lower())
                ]
                _save_config_atomic(cfg)
        except Exception:
            pass

    return {"ok": True, "agent": ag, "scope": sc, "target_dir": str(tdir), "rule_path": str(rp), "removed": removed_file}


def cmd_install_rule(args: argparse.Namespace) -> int:
    agent = (args.agent or "antigravity").strip().lower()
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    if scope == "global":
        gt = global_rule_target(agent)
        if gt is None:
            print(f"Agent '{agent}' only supports --scope project.", file=sys.stderr)
            return 2
        target_dir, out_path = gt[0].resolve(), gt[1].resolve()
    else:
        target_dir = Path(args.target or os.getcwd()).resolve()
        out_path = _rule_file_for_agent(agent, target_dir, scope="project")

    cli_bat = (BASE_DIR / "wincontrol.bat").resolve()
    content = _render_rule(agent, cli_bat, scope=scope)

    if agent in ("antigravity", "cursor"):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
    elif agent in ("codex", "claude", "generic"):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.is_file():
            old = out_path.read_text(encoding="utf-8")
            start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
            s = old.find(start_m)
            e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
            if s != -1 and e_pos != -1:
                e = e_pos + len(end_m)
                new_txt = old[:s] + content.strip() + old[e:]
            else:
                new_txt = old.rstrip() + "\n\n" + content
            out_path.write_text(new_txt, encoding="utf-8")
        else:
            out_path.write_text(content, encoding="utf-8")
    else:
        print(f"Unsupported agent: {agent}", file=sys.stderr)
        return 2

    _record_connected_host(agent, target_dir, out_path, scope=scope)

    res = {
        "ok": True,
        "agent": agent,
        "scope": scope,
        "rule_path": str(out_path),
        "cli_path": str(cli_bat),
        "note": "新开一个对话即可生效（无需重启整个客户端）；随时可关闭顶部开关秒停或点移除无痕回滚。",
    }
    _print_result(res, args.format)
    return 0


def cmd_uninstall_rule(args: argparse.Namespace) -> int:
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    res = remove_host_rule(args.agent, args.target or os.getcwd(), scope=scope)
    _print_result(res, args.format)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wincontrol", description="WinControl_MCP v0.3.0 Unified Duplex CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    # delegate
    pd = sub.add_parser("delegate", help="Delegate a task to Gemini Web (0-token-wait)")
    pd.add_argument("--task", default="", help="Inline task prompt")
    pd.add_argument("--task-file", default="", help="Read task prompt from UTF-8 file")
    pd.add_argument("--cwd", default="", help="Target workspace directory")
    pd.add_argument("--host-agent", default="cli", help="Caller agent name (antigravity/codex/claude/cursor/cli)")
    pd.add_argument("--mode", choices=["auto", "mcp", "bundle"], default="auto", help="Execution mode")
    pd.add_argument("--account", default="auto", help="Account ID/label or 'auto'")
    pd.add_argument("--model", default="", help="Comma-separated model candidates (e.g. Neon,Hydrogen,Auto)")
    pd.add_argument("--ui-mode", choices=["auto", "chat", "task"], default="auto")
    pd.add_argument("--attach", action="append", default=[], help="Attach local image/PDF/file (repeatable)")
    pd.add_argument("--attach-any", action="store_true", help="Allow attaching files outside workspace roots")
    pd.add_argument("--context-file", action="append", default=[], help="Context file to bundle on fallback mode")
    pd.add_argument("--isolate", action="store_true", help="Run inside external git worktree")
    pd.add_argument("--base-ref", default="HEAD", help="Base ref for --isolate")
    pd.add_argument("--export-patch-only", action="store_true", help="Export .patch instead of committing branch")
    pd.add_argument("--allow-write", action="append", default=[], help="Allowed write glob (repeatable)")
    pd.add_argument("--forbid-write", action="append", default=[], help="Forbidden write glob (repeatable)")
    pd.add_argument("--verify", default="", help="Verification command to run in bundle fallback mode")
    pd.add_argument("--detach", action="store_true", help="Run in background worker and return task_id immediately")
    pd.add_argument("--max-wait-sec", type=int, default=240, help="Max wait seconds")
    pd.add_argument("--format", choices=["json", "text"], default="json")
    pd.set_defaults(func=cmd_delegate)

    # internal detached worker
    pwk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    pwk.add_argument("--task-id", required=True)
    pwk.add_argument("--max-wait-sec", type=int, default=240)
    pwk.add_argument("--attach-any", action="store_true")
    pwk.add_argument("--context-file", action="append", default=[])
    pwk.set_defaults(func=cmd_worker)

    # wait
    pw = sub.add_parser("wait", help="Wait for a detached task with 0 host tokens")
    pw.add_argument("task_id")
    pw.add_argument("--max-wait-sec", type=int, default=300)
    pw.add_argument("--format", choices=["json", "text"], default="json")
    pw.set_defaults(func=cmd_wait)

    # status
    ps = sub.add_parser("status", help="Show delegate task queue, human events, and cooldowns")
    ps.add_argument("--format", choices=["json", "text"], default="json")
    ps.set_defaults(func=cmd_status)

    # doctor
    pdoc = sub.add_parser("doctor", help="End-to-end health check for gateway, tunnel, Chrome CDP, and DevMode")
    pdoc.add_argument("--format", choices=["json", "text"], default="text")
    pdoc.set_defaults(func=cmd_doctor)

    # install-rule
    pir = sub.add_parser("install-rule", help="Install delegation rule for Antigravity, Codex, Claude, Cursor, or generic")
    pir.add_argument("--agent", choices=["antigravity", "codex", "claude", "cursor", "generic"], required=True)
    pir.add_argument("--scope", choices=["global", "project"], default="project", help="global (all projects) or project (single folder)")
    pir.add_argument("--target", default="", help="Target project/workspace directory (for --scope project)")
    pir.add_argument("--format", choices=["json", "text"], default="json")
    pir.set_defaults(func=cmd_install_rule)

    # uninstall-rule
    pur = sub.add_parser("uninstall-rule", help="Safely remove installed delegation rule")
    pur.add_argument("--agent", choices=["antigravity", "codex", "claude", "cursor", "generic"], required=True)
    pur.add_argument("--scope", choices=["global", "project"], default="project", help="global or project")
    pur.add_argument("--target", default="", help="Target project/workspace directory (for --scope project)")
    pur.add_argument("--format", choices=["json", "text"], default="json")
    pur.set_defaults(func=cmd_uninstall_rule)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
