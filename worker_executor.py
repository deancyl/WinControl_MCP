"""WinControl_MCP Worker Task Executor (split from delegate_cli.py).

Handles detached worker runtime state, worktree isolation, callback orchestration,
account failover, rate-limit handling, and turn finalization. Shared/monkeypatchable
symbols are resolved dynamically via `_cli()` to preserve 100% test compatibility.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from loop_runner import _format_live_model_label


def _cli() -> Any:
    mod = sys.modules.get("delegate_cli")
    if mod is not None:
        return mod
    import delegate_cli
    return delegate_cli


@dataclass
class _WorkerRuntime:
    """Mutable per-task execution state shared across worker callbacks and failover."""

    task_id: str
    acc: dict[str, Any]
    acc_id: str
    exec_mode: str
    port: int
    authuser: Any
    bmode: str
    effective_cwd: Path
    strategy: dict[str, Any]
    live_prog: dict[str, Any]
    exec_started_mono: float
    nonce: str
    start_tag: str
    end_tag: str
    web_prompt: str = ""
    mention_app: str = ""
    all_attaches: list[Path] = field(default_factory=list)
    wt_info: _cli().worktree_iso.WorktreeInfo | None = None
    image_out_dir: Path | None = None
    image_filename_stem: str = ""
    image_aspect: str = ""
    image_style: str = ""
    image_no_text: bool = False
    image_prefer_full: bool = True
    is_resume_turn: bool = False
    resume_conv_url: str = ""
    resume_exp_cid: str = ""


def _prepare_worker_worktree(
    task: dict[str, Any], task_id: str, effective_cwd: Path, gw: _cli().GatewayClient
) -> tuple[_cli().worktree_iso.WorktreeInfo | None, Path]:
    if not task.get("isolate"):
        return None, effective_cwd
    wt_info = _cli().worktree_iso.create_isolated_worktree(
        effective_cwd, task_id, base_ref=task.get("base_ref", "HEAD")
    )
    new_cwd = wt_info.worktree_path
    gw.update_task({
        "task_id": task_id,
        "effective_cwd": str(new_cwd),
        "worktree_path": str(new_cwd),
        "isolation_branch": wt_info.branch_name,
    })
    return wt_info, new_cwd


def _build_worker_prompt_and_attaches(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    args: argparse.Namespace,
    dcfg: dict[str, Any],
    redactor: _cli().redaction.SecretRedactor,
    validated_attaches: list[Path],
    gw: _cli().GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int | None:
    """Populate ctx.web_prompt, ctx.all_attaches, ctx.mention_app. Returns exit_code if aborted early."""
    if ctx.exec_mode == "image_gen":
        raw_out = str(task.get("output_dir") or dcfg.get("image_output_dir") or "").strip()
        if raw_out:
            cand_out = Path(raw_out)
            if not cand_out.is_absolute():
                cand_out = ctx.effective_cwd / cand_out
        else:
            cand_out = ctx.effective_cwd / "outputs" / "wincontrol_images"
        ctx.image_out_dir = cand_out.resolve(strict=False)
        if not _cli().is_safe_output_dir(ctx.image_out_dir, app_dir=_cli().BASE_DIR):
            raise RuntimeError(f"非法的出图保存目录（安全拦截）：{ctx.image_out_dir}；请指定工程内的合法子目录。")
        ctx.image_filename_stem = str(task.get("filename") or "").strip() or ctx.task_id
        ok_mg, mg_state = gw.media_guard("state", account_id=ctx.acc_id)
        if ok_mg and isinstance(mg_state, dict):
            if mg_state.get("circuit_open"):
                rem_cb = int(mg_state.get("circuit_remaining_sec", 60) or 60)
                cb_reason = str(mg_state.get("circuit_reason", "consecutive_soft_refusal") or "")
                gw.report_done({
                    "task_id": ctx.task_id,
                    "status": "rate_limited",
                    "error_code": "media_circuit_open",
                    "error": f"生图保护熔断器已开启（剩余 {rem_cb}s，原因：{cb_reason}）。请稍候或执行 `wincontrol guard-reset` 手动复位。",
                    "next_steps": "可先运行 `wincontrol guard-reset` 或切换备用账号重试。",
                    "exit_code": 15,
                })
                return 15
            wait_s = float(mg_state.get("wait_sec", 0) or 0)
            if wait_s > 0.2:
                stderr_fn(f"media_pacing task={ctx.task_id} waiting={round(wait_s, 1)}s account={ctx.acc_id}")
                time.sleep(wait_s)
        gw.media_guard("start", account_id=ctx.acc_id)
        ctx.web_prompt = _cli()._build_image_generation_prompt(
            str(task.get("prompt", "") or ""),
            aspect=ctx.image_aspect,
            style=ctx.image_style,
            no_text=ctx.image_no_text,
        )
        ctx.all_attaches = validated_attaches
        return None

    if ctx.exec_mode == "mcp_duplex":
        ctx.mention_app = str(ctx.acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
        ctx.web_prompt = (
            f"请调用 `win_get_pending_task(task_id=\"{ctx.task_id}\")` 获取完整委派任务指令与工作区约束，"
            f"在工作区 `{ctx.effective_cwd}` 内自主使用 WinControl 工具完成任务后，调用 "
            f"`win_report_task_done(task_id=\"{ctx.task_id}\", status=\"completed\", summary=\"简短结论摘要\", full_markdown=\"完整结构化 Markdown 报告\", files_changed=[...])` 提交结果。"
            f"务必将完整详尽报告填入 `full_markdown`，同时在最终回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹精简总结作为兜底。"
        )
        ctx.all_attaches = validated_attaches
        return None

    ctx_files = list(getattr(args, "context_file", None) or [])
    bundle_path, n_files, _ = _cli().bundle_fallback.build_sanitized_context_bundle(
        cwd=ctx.effective_cwd,
        task_id=ctx.task_id,
        context_files=ctx_files,
        redactor=redactor,
        out_dir=_cli().RUNTIME_DIR / "bundles",
    )
    ctx.all_attaches = [bundle_path, *validated_attaches]
    ctx.web_prompt = (
        f"你正在以 WinControl 本地打包降级模式执行委派任务（task_id={ctx.task_id}，已附带脱敏上下文包，含 {n_files} 个文件）。\n"
        f"任务要求：\n{task.get('prompt', '')}\n\n"
        f"输出规范：\n"
        f"1. 请在回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹你的最终结论摘要。\n"
        f"2. 如果需要修改或新建本地文件，请在回复中使用如下格式包裹完整文件内容：\n"
        f"<<<WINCONTROL_FILE path=\"相对路径\">>>\n文件内容\n<<<END_WINCONTROL_FILE>>>\n"
        f"3. 严禁在待写入文件中输出 `[REDACTED` 占位符。"
    )
    return None


def _make_worker_callbacks(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    gw: _cli().GatewayClient,
    human_grace_sec: int,
    stderr_fn: Callable[[str], None],
) -> dict[str, Callable[..., Any]]:
    """Build turn callbacks that read mutable fields dynamically from `ctx` (failover-safe)."""

    def _poll_external_done() -> dict[str, Any] | None:
        if ctx.exec_mode != "mcp_duplex":
            return None
        ok_g, res_g = gw.get_task(ctx.task_id)
        if ok_g and isinstance(res_g, dict):
            t_now = res_g.get("task") or {}
            if t_now.get("status") in _cli().task_bus.TERMINAL_STATES:
                return t_now
        return None

    def _on_human(kind: str, message: str, page_url: str) -> None:
        gw.update_task({
            "task_id": ctx.task_id,
            "awaiting_human": {
                "kind": kind,
                "message": message,
                "window_hint": "Gemini",
                "page_url": page_url,
                "account_id": ctx.acc_id,
                "grace_sec": human_grace_sec,
            },
        })

    def _on_human_resolved() -> None:
        gw.update_task({"task_id": ctx.task_id, "clear_awaiting_human": True})

    def _on_heartbeat() -> None:
        gw.update_task({"task_id": ctx.task_id, "heartbeat": True})
        now_m = time.monotonic()
        if (now_m - float(ctx.live_prog["last_stderr_mono"])) >= 30.0:
            ctx.live_prog["last_stderr_mono"] = now_m
            elapsed = int(now_m - ctx.exec_started_mono)
            stderr_fn(
                f"running task={ctx.task_id} elapsed={elapsed}s ui_mode={ctx.live_prog['ui_mode']} "
                f"model={_format_live_model_label(ctx.live_prog['model'], ctx.is_resume_turn)} mcp_calls={ctx.live_prog['mcp_calls']}"
            )

    def _on_mode_resolved(info: dict[str, str]) -> None:
        upd: dict[str, Any] = {"task_id": ctx.task_id}
        for k in ("resolved_ui_mode", "resolved_model", "resolved_thinking_level", "ui_mode_fallback_reason"):
            val = str(info.get(k, "") or "").strip()
            if val:
                upd[k] = val
        if info.get("resolved_ui_mode"):
            ctx.live_prog["ui_mode"] = str(info["resolved_ui_mode"])
        if info.get("resolved_model"):
            ctx.live_prog["model"] = str(info["resolved_model"])
        if info.get("resolved_thinking_level"):
            ctx.live_prog["thinking_level"] = str(info["resolved_thinking_level"])
        if len(upd) > 1:
            gw.update_task(upd)
        stderr_fn(
            f"active task={ctx.task_id} ui_mode={ctx.live_prog['ui_mode']} "
            f"model={_format_live_model_label(ctx.live_prog['model'], ctx.is_resume_turn)} thinking={ctx.live_prog['thinking_level'] or 'auto'}"
        )

    def _on_conversation_url(conv_url: str) -> None:
        if not conv_url:
            return
        gw.update_task({"task_id": ctx.task_id, "conversation_url": conv_url})
        if ctx.exec_mode == "image_gen":
            try:
                _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).record_pending(
                    task_id=ctx.task_id,
                    account_id=ctx.acc_id,
                    conversation_url=conv_url,
                    cwd=str(ctx.effective_cwd),
                    output_dir=str(ctx.image_out_dir or ""),
                    filename=ctx.image_filename_stem,
                    aspect=ctx.image_aspect,
                    prompt=str(task.get("prompt", "") or ""),
                )
            except Exception as exc:
                _cli()._stderr_warn("media_record_pending", exc)

    def _poll_gateway_progress() -> tuple[float, int, bool]:
        started = False
        last_act = 0.0
        total_calls = 0
        ok_g, res_g = gw.get_task(ctx.task_id)
        if ok_g and isinstance(res_g, dict):
            t_now = res_g.get("task") or {}
            s_ts = float(t_now.get("started_at", 0.0) or 0.0)
            if s_ts > 0:
                started = True
                last_act = max(last_act, s_ts)
        ok_c, csnap = gw.list_clients()
        if ok_c and isinstance(csnap, dict):
            acc_lbl = str(ctx.acc.get("label", "") or "").strip().lower()
            cur_id = ctx.acc_id.lower()
            for b in (csnap.get("accounts") or []):
                if not isinstance(b, dict) or b.get("is_local"):
                    continue
                b_raw = str(b.get("raw_account", "") or "").strip().lower()
                b_name = str(b.get("account_name", "") or "").strip().lower()
                if b_raw in (cur_id, acc_lbl) or b_name in (cur_id, acc_lbl):
                    total_calls += int(b.get("tool_calls", 0) or 0)
                    if b.get("current_calls"):
                        last_act = max(last_act, time.time())
        ctx.live_prog["mcp_calls"] = total_calls
        return (round(last_act, 1), total_calls, started)

    def _open_tab(force_new: bool) -> dict[str, Any]:
        if ctx.is_resume_turn:
            return _cli().cdp_driver.open_or_attach_conversation_tab(ctx.port, ctx.resume_conv_url)
        return _cli().cdp_driver.open_or_reuse_gemini_tab(
            ctx.port,
            ctx.authuser,
            new_chat=True,
            browser_mode=ctx.bmode,
            force_new_tab=force_new,
        )

    def _can_retry_send_not_submitted() -> bool:
        if ctx.is_resume_turn:
            return False
        try:
            if _poll_external_done() is not None:
                return False
            if ctx.exec_mode == "mcp_duplex":
                _, t_calls, started_flag = _poll_gateway_progress()
                if started_flag or t_calls > 0:
                    return False
        except Exception:
            return False
        return True

    def _run_one_turn(
        *,
        ws_url: str,
        ui_mode: str,
        thinking_level: str,
        model_candidates: list[str],
        timeout_sec: float,
        idle_timeout_sec: float,
    ) -> dict[str, Any]:
        return _cli().cdp_driver.run_gemini_web_turn(
            ws_url=ws_url,
            prompt=ctx.web_prompt,
            nonce=ctx.nonce,
            mention_app=ctx.mention_app,
            model_candidates=model_candidates,
            ui_mode=ui_mode,
            thinking_level=thinking_level,
            attach_files=ctx.all_attaches,
            timeout_sec=timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            human_grace_sec=float(human_grace_sec),
            poll_external_done=_poll_external_done,
            poll_gateway_progress=_poll_gateway_progress if ctx.exec_mode == "mcp_duplex" else None,
            on_conversation_url=_on_conversation_url,
            on_mode_resolved=_on_mode_resolved,
            on_awaiting_human=_on_human,
            on_human_resolved=_on_human_resolved,
            on_heartbeat=_on_heartbeat,
            diag_dir=_cli().RUNTIME_DIR / "diag",
            task_id=ctx.task_id,
            resume_existing=ctx.is_resume_turn,
            expected_conversation_id=ctx.resume_exp_cid,
            media_mode=(ctx.exec_mode == "image_gen"),
            output_dir=ctx.image_out_dir,
            filename_stem=ctx.image_filename_stem,
            cwd=ctx.effective_cwd,
            expected_aspect=ctx.image_aspect,
            prefer_full_size=ctx.image_prefer_full,
            cdp_port=ctx.port,
        )

    return {
        "poll_gateway_progress": _poll_gateway_progress,
        "open_tab": _open_tab,
        "can_retry_send": _can_retry_send_not_submitted,
        "run_one_turn": _run_one_turn,
    }


def _maybe_failover_worker_account(
    ctx: _WorkerRuntime,
    cfg: dict[str, Any],
    task: dict[str, Any],
    args: argparse.Namespace,
    gw: _cli().GatewayClient,
    turn: dict[str, Any],
    *,
    tunnel_ok: bool,
    chrome_path: str,
    model_cands: list[str],
    cbs: dict[str, Callable[..., Any]],
    emit_notice: Callable[[str], None],
    stderr_fn: Callable[[str], None],
) -> dict[str, Any]:
    """Bounded single-hop cross-account failover when rate-limited with zero side effects."""
    req_acc_name = str(task.get("account_id", "auto") or "auto")
    gw_calls_for_failover = int(ctx.live_prog.get("mcp_calls", 0) or 0)
    if ctx.exec_mode == "mcp_duplex" and turn.get("status") == "rate_limited" and gw_calls_for_failover == 0:
        try:
            _, polled_calls, started_flag = cbs["poll_gateway_progress"]()
            gw_calls_for_failover = max(gw_calls_for_failover, int(polled_calls or 0))
            if started_flag:
                gw_calls_for_failover = max(gw_calls_for_failover, 1)
        except Exception:
            gw_calls_for_failover = 1

    if not _cli().can_failover_after_rate_limit(
        requested_account=req_acc_name,
        is_resume=ctx.is_resume_turn,
        already_failed_over=False,
        turn=turn,
        gateway_tool_calls=gw_calls_for_failover,
    ):
        return turn

    alt_acc = _cli().select_failover_account(
        cfg,
        failed_account_id=ctx.acc_id,
        exec_mode=ctx.exec_mode,
        cooldowns=gw.list_cooldowns(),
        tunnel_online=tunnel_ok,
    )
    if alt_acc is None:
        return turn

    prev_acc_id = ctx.acc_id
    ok_alt_ch, alt_ch_msg = _cli()._ensure_account_chrome(gw, alt_acc, chrome_path=chrome_path, visible=False)
    if not ok_alt_ch:
        emit_notice(f"备用账号 {alt_acc.get('id', '')} 浏览器未就绪，跳过切换：{alt_ch_msg}")
        return turn

    ctx.acc = alt_acc
    ctx.acc_id = str(alt_acc.get("id", "default"))
    ctx.port = int(alt_acc.get("cdp_port", 9222) or 9222)
    ctx.authuser = alt_acc.get("authuser")
    ctx.bmode = str(alt_acc.get("browser_mode", "managed_profile") or "managed_profile")
    if ctx.exec_mode == "mcp_duplex":
        ctx.mention_app = str(alt_acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
    ctx.strategy = _cli().resolve_web_session_strategy(
        cfg,
        ctx.acc,
        task,
        ctx.exec_mode,
        cooldowns=gw.list_cooldowns(),
        explicit_max_wait=getattr(args, "max_wait_sec", None),
        explicit_idle_timeout=getattr(args, "idle_timeout_sec", None),
    )
    if ctx.exec_mode == "image_gen":
        gw.media_guard("start", account_id=ctx.acc_id)
    gw.update_task({"task_id": ctx.task_id, "resolved_account": ctx.acc_id})
    emit_notice(f"账号 {prev_acc_id} 触发限流（已确认零副作用），自动切换备用账号 {ctx.acc_id} 接力执行。")
    stderr_fn(f"account_failover task={ctx.task_id} from={prev_acc_id} to={ctx.acc_id} mode={ctx.exec_mode}")
    turn = _cli()._run_turn_with_self_heal(
        acc_id=ctx.acc_id,
        strategy=ctx.strategy,
        model_cands=model_cands,
        open_tab_fn=cbs["open_tab"],
        run_turn_fn=cbs["run_one_turn"],
        set_cooldown_fn=lambda k, sec, r: gw.set_cooldown(k, sec, r),
        notice_fn=emit_notice,
        is_resume=ctx.is_resume_turn,
        cooldown_channel="image" if ctx.exec_mode == "image_gen" else "",
        can_retry_send_not_submitted_fn=cbs["can_retry_send"],
    )
    turn["account_failover_from"] = prev_acc_id
    return turn


def _handle_rate_limited_turn(
    ctx: _WorkerRuntime, cfg: dict[str, Any], turn: dict[str, Any], gw: _cli().GatewayClient
) -> int:
    if ctx.wt_info is not None:
        try:
            if _cli().worktree_iso.is_worktree_clean(ctx.wt_info):
                _cli().worktree_iso._remove_worktree(
                    ctx.wt_info.repo_root, ctx.wt_info.worktree_path, ctx.wt_info.branch_name, delete_branch=True
                )
            else:
                patch_rl = _cli().worktree_iso.abort_and_preserve_patch(ctx.wt_info, ctx.task_id, _cli().RUNTIME_DIR / "reports")
                if patch_rl:
                    gw.update_task({"task_id": ctx.task_id, "patch_path": patch_rl})
            ctx.wt_info = None
        except Exception as exc:
            _cli()._stderr_warn("rate_limit_worktree_cleanup", exc)
    relay_hint = ""
    if ctx.exec_mode == "image_gen":
        other_accs = [str(a.get("id", "")) for a in _cli().get_accounts(cfg) if str(a.get("id", "")) and str(a.get("id", "")) != ctx.acc_id]
        if other_accs:
            att_hint = f' --attach "{ctx.all_attaches[0]}"' if ctx.all_attaches else ""
            relay_hint = f'可切换备用账号接力：`wincontrol image --account {other_accs[0]} --cwd "{ctx.effective_cwd}"{att_hint} --task "..."`'
    gw.report_done({
        "task_id": ctx.task_id,
        "status": "rate_limited",
        "error": turn.get("error", ""),
        "next_steps": relay_hint,
        "exit_code": 15,
    })
    return 15


def _finalize_image_gen_turn(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    turn: dict[str, Any],
    gw: _cli().GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int:
    saved_imgs = list(turn.get("images") or [])
    if not saved_imgs:
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "failed",
            "error_code": "no_image_generated",
            "error": "未提取到有效生成图片（Fail-Closed）。",
            "images": [],
            "image_tool_activated": turn.get("image_tool_activated"),
            "exit_code": 1,
        })
        return 1
    gw.media_guard("success", account_id=ctx.acc_id)
    manifest_path_str = ""
    if not bool(task.get("no_manifest", False)) and ctx.image_out_dir is not None:
        try:
            m_path, _ = _cli().media_store.update_storyboard_manifest(
                ctx.image_out_dir,
                cwd=ctx.effective_cwd,
                task_id=ctx.task_id,
                images=saved_imgs,
                prompt_summary=str(task.get("prompt", "") or ""),
                aspect=ctx.image_aspect,
                conversation_url=str(turn.get("conversation_url") or ""),
            )
            manifest_path_str = str(m_path)
        except Exception as exc:
            _cli()._stderr_warn("storyboard_manifest", exc)
            manifest_path_str = ""
    try:
        _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).mark_harvested(ctx.task_id, images=saved_imgs)
    except Exception as exc:
        _cli()._stderr_warn("media_mark_harvested", exc)
    img_paths = [str(im.get("path", "")) for im in saved_imgs if im.get("path")]
    first_dim = f"{saved_imgs[0].get('width', 0)}x{saved_imgs[0].get('height', 0)}"
    img_summary = f"已生成 {len(saved_imgs)} 张图片 ({first_dim})，保存至：{', '.join(img_paths)}"
    gw.report_done({
        "task_id": ctx.task_id,
        "status": "completed",
        "summary": img_summary,
        "full_markdown": f"# WinControl 出图结果 ({ctx.task_id})\n\n" + "\n".join(f"- `{p}`" for p in img_paths) + (f"\n\n## Gemini 附言\n\n{turn.get('reply', '')}" if turn.get("reply") else ""),
        "files_changed": img_paths,
        "images": saved_imgs,
        "manifest_path": manifest_path_str,
        "image_tool_activated": turn.get("image_tool_activated"),
        "exit_code": 0,
    })
    stderr_fn(f"completed task={ctx.task_id} mode=image_gen images={len(saved_imgs)} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s")
    return 0


def _finalize_non_image_turn(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    turn: dict[str, Any],
    gw: _cli().GatewayClient,
    stderr_fn: Callable[[str], None],
) -> int:
    files_changed: list[str] = []
    if ctx.exec_mode == "bundle_fallback":
        raw_reply = str(turn.get("raw_reply") or turn.get("reply") or "")
        blocks = _cli().bundle_fallback.parse_file_blocks(raw_reply)
        if blocks:
            cp_store = _cli().checkpoints.CheckpointStore(_cli().CHECKPOINT_DIR)
            live_cfg = _cli().load_config()
            apply_res = _cli().bundle_fallback.apply_bundle_changes_safely(
                file_blocks=blocks,
                cwd=ctx.effective_cwd,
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

    if ctx.wt_info is not None:
        wt_res = _cli().worktree_iso.finalize_worktree(
            ctx.wt_info,
            task_id=ctx.task_id,
            export_patch_only=bool(task.get("export_patch_only", False)),
            reports_dir=_cli().RUNTIME_DIR / "reports",
        )
        gw.update_task({
            "task_id": ctx.task_id,
            "isolation_branch": wt_res.get("isolation_branch", ""),
            "commit_sha": wt_res.get("commit_sha", ""),
            "cherry_pick_cmd": wt_res.get("cherry_pick_cmd", ""),
            "patch_path": wt_res.get("patch_path", ""),
        })
        ctx.wt_info = None

    if not turn.get("external_closed"):
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "completed",
            "summary": str(turn.get("reply", "")),
            "full_markdown": str(turn.get("raw_reply") or turn.get("reply") or ""),
            "files_changed": files_changed,
            "exit_code": 0,
        })
    else:
        web_raw = str(turn.get("raw_reply") or "").strip()
        ext_t = turn.get("external_task") if isinstance(turn.get("external_task"), dict) else {}
        cur_sum = str(ext_t.get("summary") or turn.get("reply") or "").strip()
        rp_str = str(ext_t.get("report_path") or "").strip()
        cur_rep_len = len(cur_sum)
        if rp_str and Path(rp_str).is_file():
            try:
                cur_rep_len = len(Path(rp_str).read_text(encoding="utf-8", errors="replace").strip())
            except Exception:
                pass
        if web_raw and len(web_raw) > cur_rep_len + 120:
            existing_fc = list(ext_t.get("files_changed") or [])
            gw.report_done({
                "task_id": ctx.task_id,
                "status": str(ext_t.get("status") or "completed"),
                "summary": cur_sum or web_raw[:400],
                "full_markdown": web_raw,
                "files_changed": existing_fc if existing_fc else files_changed,
                "commands_run": list(ext_t.get("commands_run") or []),
                "next_steps": str(ext_t.get("next_steps") or ""),
                "exit_code": int(ext_t.get("exit_code", 0)),
            })
    stderr_fn(
        f"completed task={ctx.task_id} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s "
        f"ui_mode={turn.get('resolved_ui_mode') or ctx.live_prog['ui_mode']} "
        f"model={_format_live_model_label(turn.get('resolved_model') or ctx.live_prog['model'], ctx.is_resume_turn)}"
    )
    return 0


def _execute_worker_task(args: argparse.Namespace, task_id: str, cfg: dict[str, Any], gw: _cli().GatewayClient) -> int:
    """Run the actual delegation workflow (either inline or inside a detached worker)."""
    redactor = _cli().redaction.SecretRedactor.from_config(cfg)
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    human_grace_sec = int(dcfg.get("human_grace_sec", 120) or 120)
    chrome_path = str(dcfg.get("chrome_path", "") or "")
    allowed_roots = [Path(p).resolve() for p in cfg.get("allowed_roots", [str(_cli().BASE_DIR)])]

    ok_t, t_res = gw.get_task(task_id)
    if not ok_t or not isinstance(t_res, dict) or not t_res.get("task"):
        return 1
    task = t_res["task"]

    tunnel_ok, _ = _cli().check_tunnel_online(cfg)
    cooldowns = gw.list_cooldowns()
    acc, exec_mode, dg_reason, dg_fix = _cli().select_account_and_mode(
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
    if exec_mode == "bundle_fallback" and dg_reason:
        gw.update_task({"task_id": task_id, "downgrade_reason": dg_reason, "fix_hint": dg_fix})
        default_msg, _ = _cli().task_bus.DOWNGRADE_REASONS.get(dg_reason, (f"已降级为打包模式 ({dg_reason})", ""))
        sys.stderr.write(f"[wincontrol] NOTICE: downgraded to bundle_fallback (reason={dg_reason}) — {default_msg}\n")
        sys.stderr.flush()

    try:
        wt_info, effective_cwd = _prepare_worker_worktree(task, task_id, Path(task.get("cwd", str(_cli().BASE_DIR))).resolve(), gw)
    except Exception as exc:
        gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
        return 1

    def _stderr_progress(msg: str) -> None:
        try:
            sys.stderr.write(f"[wincontrol] {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def _emit_notice(msg: str) -> None:
        sys.stderr.write(f"[wincontrol] NOTICE: {msg}\n")
        sys.stderr.flush()

    nonce = uuid.uuid4().hex[:10]
    start_tag, end_tag = _cli().cdp_driver.result_delimiters(nonce)
    strategy = _cli().resolve_web_session_strategy(
        cfg,
        acc,
        task,
        exec_mode,
        cooldowns=cooldowns,
        explicit_max_wait=getattr(args, "max_wait_sec", None),
        explicit_idle_timeout=getattr(args, "idle_timeout_sec", None),
    )
    exec_started_mono = time.monotonic()
    resume_conv_url = str(getattr(args, "resume_url", "") or "").strip()
    resume_exp_cid = _cli().cdp_driver.extract_conversation_id(resume_conv_url) if resume_conv_url else ""
    ctx = _WorkerRuntime(
        task_id=task_id,
        acc=acc,
        acc_id=acc_id,
        exec_mode=exec_mode,
        port=int(acc.get("cdp_port", 9222) or 9222),
        authuser=acc.get("authuser"),
        bmode=str(acc.get("browser_mode", "managed_profile") or "managed_profile"),
        effective_cwd=effective_cwd,
        strategy=strategy,
        live_prog={
            "ui_mode": strategy["ui_mode"],
            "thinking_level": strategy["thinking_level"] or ("task_native" if strategy["ui_mode"] == "task" else ""),
            "model": "",
            "mcp_calls": 0,
            "last_stderr_mono": exec_started_mono,
        },
        exec_started_mono=exec_started_mono,
        nonce=nonce,
        start_tag=start_tag,
        end_tag=end_tag,
        wt_info=wt_info,
        image_aspect=str(task.get("aspect", "") or "").strip(),
        image_style=str(task.get("style", "") or "").strip(),
        image_no_text=bool(task.get("no_text", False)),
        image_prefer_full=bool(dcfg.get("image_prefer_full_size", True)),
        is_resume_turn=bool(resume_conv_url and resume_exp_cid),
        resume_conv_url=resume_conv_url,
        resume_exp_cid=resume_exp_cid,
    )

    try:
        ok_ch, ch_msg = _cli()._ensure_account_chrome(gw, ctx.acc, chrome_path=chrome_path, visible=False)
        if not ok_ch:
            raise RuntimeError(ch_msg)

        auto_temp_pass = bool(dcfg.get("auto_temp_pass", True))
        host_ag_worker = str(task.get("host_agent") or "cli").strip().lower()
        eff_attach_roots = list(allowed_roots)
        if ctx.wt_info:
            eff_attach_roots.append(ctx.effective_cwd)
        elif auto_temp_pass and _cli().is_global_skill_installed(host_ag_worker) and _cli().is_safe_temp_delegate_root(ctx.effective_cwd):
            eff_attach_roots.append(ctx.effective_cwd)
        validated_attaches = _cli().cdp_driver.validate_attach_files(
            list(task.get("attach_files") or []),
            allowed_roots=eff_attach_roots,
            app_dir=_cli().BASE_DIR,
            redactor=redactor,
            attach_any=bool(getattr(args, "attach_any", False)),
        )

        gw.update_task({
            "task_id": task_id,
            "resolved_preset": strategy["preset"],
            "resolved_ui_mode": strategy["ui_mode"],
            "resolved_thinking_level": strategy["thinking_level"] or ("task_native" if strategy["ui_mode"] == "task" else ""),
            "ui_mode_fallback_reason": strategy["ui_mode_fallback_reason"],
        })
        _stderr_progress(
            f"dispatched task={task_id} mode={exec_mode} preset={strategy['preset']} "
            f"ui_mode={ctx.live_prog['ui_mode']} thinking={ctx.live_prog['thinking_level'] or 'auto'} "
            f"account={ctx.acc.get('label', ctx.acc_id)} max_wait={int(strategy['max_wait_sec'])}s"
        )
        if strategy["ui_mode_fallback_reason"]:
            _stderr_progress(
                f"NOTICE: ui_mode fallback ({strategy['ui_mode_fallback_reason']}) -> {strategy['ui_mode']} ({strategy['thinking_level']})"
            )

        early_rc = _build_worker_prompt_and_attaches(ctx, task, args, dcfg, redactor, validated_attaches, gw, _stderr_progress)
        if early_rc is not None:
            return early_rc

        model_cands = list(task.get("model_candidates") or dcfg.get("default_model_candidates") or _cli().DEFAULT_MODEL_CANDIDATES)
        cbs = _make_worker_callbacks(ctx, task, gw, human_grace_sec, _stderr_progress)
        turn = _cli()._run_turn_with_self_heal(
            acc_id=ctx.acc_id,
            strategy=ctx.strategy,
            model_cands=model_cands,
            open_tab_fn=cbs["open_tab"],
            run_turn_fn=cbs["run_one_turn"],
            set_cooldown_fn=lambda k, sec, r: gw.set_cooldown(k, sec, r),
            notice_fn=_emit_notice,
            is_resume=ctx.is_resume_turn,
            cooldown_channel="image" if exec_mode == "image_gen" else "",
            can_retry_send_not_submitted_fn=cbs["can_retry_send"],
        )
        turn = _maybe_failover_worker_account(
            ctx, cfg, task, args, gw, turn,
            tunnel_ok=tunnel_ok, chrome_path=chrome_path, model_cands=model_cands,
            cbs=cbs, emit_notice=_emit_notice, stderr_fn=_stderr_progress,
        )

        model_downgraded_reason = str(
            turn.get("model_downgraded_reason")
            or _cli().cdp_driver.detect_model_downgrade_to_auto(model_cands, str(turn.get("resolved_model") or ""))
        )
        if model_downgraded_reason:
            _emit_notice("检测到当前账号未能选中指定模型并回退为 Auto，请确认该账号的 Google Gemini 历史记录（Activity）已开启。")

        upd_meta: dict[str, Any] = {"task_id": task_id}
        for mk in (
            "resolved_model", "resolved_ui_mode", "resolved_thinking_level",
            "ui_mode_fallback_reason", "mode_escalated_reason", "conversation_url", "diag_path",
        ):
            if turn.get(mk):
                upd_meta[mk] = turn[mk]
        if model_downgraded_reason:
            upd_meta["model_downgraded_reason"] = model_downgraded_reason
        if len(upd_meta) > 1:
            gw.update_task(upd_meta)

        if turn.get("status") == "rate_limited":
            return _handle_rate_limited_turn(ctx, cfg, turn, gw)
        if turn.get("status") == "needs_human":
            gw.report_done({"task_id": task_id, "status": "needs_human", "error": turn.get("error", ""), "exit_code": 4})
            return 4
        if turn.get("status") != "completed":
            if exec_mode == "image_gen" and turn.get("soft_refusal"):
                gw.media_guard("soft_failure", reason=str(turn.get("error", "soft_refusal") or "soft_refusal"))
            if exec_mode == "image_gen" and turn.get("error_code") == "no_image_generated":
                raw_img_reply = str(turn.get("reply", "") or "").strip()
                low_img_reply = " ".join(raw_img_reply.lower().split())
                if low_img_reply in ("edit", "download", "download full size", "share", "copy", "more") or (
                    low_img_reply.startswith("you can also:") and "reusable style" in low_img_reply
                ):
                    raw_img_reply = ""
                gw.report_done({
                    "task_id": task_id,
                    "status": "failed",
                    "error_code": "no_image_generated",
                    "error": str(turn.get("error", "未生成有效图片")),
                    "summary": raw_img_reply,
                    "images": [],
                    "image_tool_activated": turn.get("image_tool_activated"),
                    "exit_code": 1,
                })
                return 1
            raise RuntimeError(turn.get("error", "委派执行失败"))

        if exec_mode == "image_gen":
            return _finalize_image_gen_turn(ctx, task, turn, gw, _stderr_progress)
        return _finalize_non_image_turn(ctx, task, turn, gw, _stderr_progress)
    except Exception as exc:
        patch_saved = ""
        if ctx.wt_info is not None:
            try:
                patch_saved = _cli().worktree_iso.abort_and_preserve_patch(ctx.wt_info, task_id, _cli().RUNTIME_DIR / "reports")
            except Exception as wt_exc:
                _cli()._stderr_warn("abort_preserve_patch", wt_exc)
        if patch_saved:
            gw.update_task({"task_id": task_id, "patch_path": patch_saved})
        gw.report_done({"task_id": task_id, "status": "failed", "error": str(exc), "exit_code": 1})
        return 1
