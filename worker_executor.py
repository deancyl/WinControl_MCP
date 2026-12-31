"""WinControl_MCP Worker Task Executor (split from delegate_cli.py).

Handles detached worker runtime state, worktree isolation, callback orchestration,
account failover, rate-limit handling, and turn finalization. Shared/monkeypatchable
symbols are resolved dynamically via `_cli()` to preserve 100% test compatibility.
"""

from __future__ import annotations

import argparse
import re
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
    image_count: int = 1
    image_resolution: str = ""
    model_override: str = ""
    is_resume_turn: bool = False
    allow_warm_reuse: bool = False
    reused_warm_tab: bool = False
    human_captcha_cooldown_sec: int = 300
    initial_account_mcp_calls: int = 0
    require_mention_chip: bool = False
    resume_conv_url: str = ""
    resume_exp_cid: str = ""
    image_engine_policy: str = "flow_first"
    video_engine_policy: str = "gemini_web_first"
    video_model: str = "veo_3_1_lite"
    video_resolution: str = "720p"
    video_out_dir: Path | None = None
    video_filename_stem: str = ""
    video_image_start: Path | None = None
    video_image_end: Path | None = None
    video_max_credits: int = 30
    video_confirm_credits: int | None = None
    video_confirm_before_spend: bool = True
    video_no_spend: bool = False
    last_engine_used: str = ""
    last_submit_state: str = ""
    last_charged: str = ""
    strict_non_image_attach: bool = False
    prompt_txt_fallback_body: str = ""
    tool_requested: str = "none"
    allow_tool_fallback: bool = False
    artifact_name: str = ""
    artifact_output_dir: str = ""
    show_browser: bool = False


FLOW_FALLBACK_ERROR_CODES = frozenset({
    "flow_geo_blocked",
    "flow_auth_required",
    "flow_quota_exhausted",
    "flow_ui_unavailable",
    "flow_submit_not_accepted",
})


def _resolve_image_engine_policy(args: argparse.Namespace, dcfg: dict[str, Any], is_resume: bool) -> str:
    """Resolve effective image engine policy: resume forces gemini_web; CLI --engine overrides config."""
    if is_resume:
        return "gemini_web"
    cli_eng = str(getattr(args, "engine", "") or "auto").strip().lower()
    if cli_eng == "flow":
        return "flow_only"
    if cli_eng in ("gemini", "gemini_web"):
        return "gemini_web"
    if cli_eng in ("flow_first", "flow_only"):
        return cli_eng
    cfg_eng = str(dcfg.get("image_engine", "flow_first") or "flow_first").strip().lower()
    if cfg_eng in ("flow_first", "gemini_web", "flow_only"):
        return cfg_eng
    return "flow_first"


def _resolve_video_engine_policy(args: argparse.Namespace, dcfg: dict[str, Any]) -> str:
    """Resolve effective video engine policy: CLI --engine overrides config delegate.video_engine."""
    cli_eng = str(getattr(args, "engine", "") or "auto").strip().lower()
    if cli_eng == "flow":
        return "flow"
    if cli_eng in ("gemini", "gemini_web", "gemini_web_first"):
        return "gemini_web_first"
    cfg_eng = str(dcfg.get("video_engine", "gemini_web_first") or "gemini_web_first").strip().lower()
    if cfg_eng in ("gemini_web_first", "off", "flow"):
        return cfg_eng
    return "gemini_web_first"


def _normalize_flow_video_model_and_res(raw_model: str, dcfg: dict[str, Any]) -> tuple[str, str]:
    m = str(raw_model or dcfg.get("flow_video_model", "veo_3_1_lite") or "veo_3_1_lite").strip()
    low = m.lower()
    if low == "omni_1_2_flash_360p":
        return "omni_1_2_flash_360p", "360p"
    if low == "omni_1_2_flash_720p":
        return "omni_1_2_flash_720p", "720p"
    return m, "720p"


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
        pacing_engine = "flow" if ctx.image_engine_policy in ("flow_first", "flow_only") else "gemini"
        ok_mg, mg_state = gw.media_guard("state", account_id=ctx.acc_id, engine=pacing_engine)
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
                stderr_fn(f"media_pacing task={ctx.task_id} engine={pacing_engine} waiting={round(wait_s, 1)}s account={ctx.acc_id}")
                time.sleep(wait_s)
        gw.media_guard("start", account_id=ctx.acc_id, engine=pacing_engine)
        ctx.web_prompt = _cli()._build_image_generation_prompt(
            str(task.get("prompt", "") or ""),
            aspect=ctx.image_aspect,
            style=ctx.image_style,
            no_text=ctx.image_no_text,
            include_aspect_hint=True,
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
    raw_prompt = str(task.get("prompt", "") or "")
    full_bundle_prompt = (
        f"你正在以 WinControl 本地打包降级模式执行委派任务（task_id={ctx.task_id}，已附带脱敏上下文包，含 {n_files} 个文件）。\n"
        f"任务要求：\n{raw_prompt}\n\n"
        f"输出规范：\n"
        f"1. 请在回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹你的最终结论摘要。\n"
        f"2. 如果需要修改或新建本地文件，请在回复中使用如下格式包裹完整文件内容：\n"
        f"<<<WINCONTROL_FILE path=\"相对路径\">>>\n文件内容\n<<<END_WINCONTROL_FILE>>>\n"
        f"3. 严禁在待写入文件中输出 `[REDACTED` 占位符。"
    )
    max_txt_chars = dcfg.get("long_prompt_txt_chars", _cli().bundle_fallback.LONG_PROMPT_TXT_CHARS_DEFAULT)
    max_txt_lines = dcfg.get("long_prompt_txt_lines", _cli().bundle_fallback.LONG_PROMPT_TXT_LINES_DEFAULT)
    if _cli().bundle_fallback.should_offload_prompt_to_txt(
        raw_prompt,
        exec_mode=ctx.exec_mode,
        max_chars=max_txt_chars,
        max_lines=max_txt_lines,
    ):
        prompt_path, _ = _cli().bundle_fallback.write_sanitized_prompt_attachment(
            task_id=ctx.task_id,
            prompt=raw_prompt,
            redactor=redactor,
            out_dir=_cli().RUNTIME_DIR / "bundles",
        )
        preview = " ".join(raw_prompt.split())[:200]
        ctx.all_attaches = [prompt_path, bundle_path, *validated_attaches]
        ctx.strict_non_image_attach = True
        ctx.prompt_txt_fallback_body = full_bundle_prompt
        ctx.web_prompt = (
            f"你正在以 WinControl 本地打包降级模式执行委派任务（task_id={ctx.task_id}）。\n"
            f"由于任务指令较长（{len(raw_prompt)} 字符），完整任务指令已脱敏存放于附件 `{prompt_path.name}`；"
            f"本地上下文包位于附件 `{bundle_path.name}`（含 {n_files} 个文件）。\n"
            f"请先完整阅读 `{prompt_path.name}`，再结合 `{bundle_path.name}` 执行。\n"
            f"任务预览：{preview}...\n\n"
            f"输出规范：\n"
            f"1. 请在回复末尾用纯文本标记 {ctx.start_tag} 与 {ctx.end_tag} 包裹你的最终结论摘要。\n"
            f"2. 如果需要修改或新建本地文件，请在回复中使用如下格式包裹完整文件内容：\n"
            f"<<<WINCONTROL_FILE path=\"相对路径\">>>\n文件内容\n<<<END_WINCONTROL_FILE>>>\n"
            f"3. 严禁在待写入文件中输出 `[REDACTED` 占位符。"
        )
    else:
        ctx.all_attaches = [bundle_path, *validated_attaches]
        ctx.strict_non_image_attach = False
        ctx.prompt_txt_fallback_body = ""
        ctx.web_prompt = full_bundle_prompt
    return None


def _acquire_isolated_tab(
    ctx: _WorkerRuntime,
    gw: _cli().GatewayClient,
    open_fn: Callable[[bool], dict[str, Any]],
    *,
    is_resume: bool = False,
    force_new: bool = False,
    max_attempts: int = 3,
    allow_warm_reuse: bool = False,
    warm_finder_fn: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Open an isolated tab and register its exclusive lease on TaskBus.

    When `allow_warm_reuse=True` (opt-in) and `not is_resume` and `not force_new`, tries to
    claim an idle healthy Gemini tab for SPA-internal New-chat reuse before cold-creating a tab.
    Default `allow_warm_reuse=False` preserves the strict force_new=True contract.
    """
    claim_fn = getattr(gw, "claim_tab_lease", None)
    if allow_warm_reuse and not is_resume and not force_new:
        list_leased = getattr(gw, "list_leased_tabs", None)
        leased_ids: set[str] = set()
        if callable(list_leased):
            try:
                leased_ids = {str(x) for x in (list_leased(cdp_port=ctx.port, exclude_task_id=ctx.task_id) or []) if x}
            except Exception:
                leased_ids = set()
        finder = warm_finder_fn or getattr(_cli().cdp_driver, "find_reusable_gemini_tab", None)
        if callable(finder):
            try:
                warm_tab = finder(ctx.port, exclude_tab_ids=leased_ids)
            except Exception:
                warm_tab = None
            if isinstance(warm_tab, dict):
                w_id = str(warm_tab.get("id") or warm_tab.get("webSocketDebuggerUrl") or "").strip()
                if w_id and warm_tab.get("webSocketDebuggerUrl"):
                    if not callable(claim_fn):
                        warm_tab["_reused_warm"] = True
                        return warm_tab
                    ok_w, _ = claim_fn(ctx.task_id, w_id, cdp_port=ctx.port, account_id=ctx.acc_id)
                    if ok_w:
                        warm_tab["_reused_warm"] = True
                        return warm_tab
    last_owner = ""
    attempts = 1 if is_resume else max(1, int(max_attempts))
    for _ in range(attempts):
        req_new = bool(force_new) if is_resume else True
        tab = open_fn(req_new)
        if not isinstance(tab, dict):
            return tab
        tab_id = str(tab.get("id") or tab.get("webSocketDebuggerUrl") or "").strip()
        if not callable(claim_fn) or not tab_id:
            return tab
        ok_l, res_l = claim_fn(ctx.task_id, tab_id, cdp_port=ctx.port, account_id=ctx.acc_id)
        if ok_l:
            return tab
        # Only retry on tab_already_leased; older servers returning 404/connection error fail open gracefully
        if isinstance(res_l, dict) and res_l.get("error_code") == "tab_already_leased":
            last_owner = str(res_l.get("owner_task_id") or "")
            continue
        return tab
    raise RuntimeError(
        f"无法为任务 {ctx.task_id} 分配独立标签页（CDP:{ctx.port} 连续 {attempts} 次命中已占用标签页 owner={last_owner}）。"
    )


_MCP_UNAVAILABLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"状态\s*[:：]\s*failed", re.IGNORECASE),
    re.compile(r"工具不可用"),
    re.compile(r"未挂载\s*wincontrol", re.IGNORECASE),
    re.compile(r"未检测到\s*wincontrol\s*工具", re.IGNORECASE),
    re.compile(r"缺少\s*win_get_pending_task", re.IGNORECASE),
    re.compile(r"win_get_pending_task.{0,24}(不可用|不存在|无法调用|missing|unavailable)", re.IGNORECASE),
    re.compile(r"win_report_task_done.{0,24}(不可用|不存在|无法调用|missing|unavailable)", re.IGNORECASE),
    re.compile(r"wincontrol.{0,24}(未启用|未连接|未挂载|不可用|not\s+(?:available|connected|enabled|mounted)|unavailable)", re.IGNORECASE),
)


def _snapshot_account_mcp_calls(gw: Any, acc: dict[str, Any], acc_id: str) -> int:
    """Read cumulative MCP gateway tool_calls for an account so per-task delta can be computed."""
    list_fn = getattr(gw, "list_clients", None)
    if not callable(list_fn):
        return 0
    try:
        ok_c, csnap = list_fn()
    except Exception:
        return 0
    if not ok_c or not isinstance(csnap, dict):
        return 0
    acc_lbl = str((acc or {}).get("label", "") or "").strip().lower()
    cur_id = str(acc_id or "").strip().lower()
    total_calls = 0
    for b in (csnap.get("accounts") or []):
        if not isinstance(b, dict) or b.get("is_local"):
            continue
        b_raw = str(b.get("raw_account", "") or "").strip().lower()
        b_name = str(b.get("account_name", "") or "").strip().lower()
        if b_raw in (cur_id, acc_lbl) or b_name in (cur_id, acc_lbl):
            total_calls += int(b.get("tool_calls", 0) or 0)
    return total_calls


def _detect_mcp_tool_unavailable(
    turn: dict[str, Any],
    *,
    exec_mode: str,
    task_started: bool,
    task_mcp_calls: int,
    is_resume: bool,
) -> tuple[bool, str]:
    """Reject false-positive completed mcp_duplex turns when zero gateway calls occurred."""
    if exec_mode != "mcp_duplex":
        return False, ""
    if str(turn.get("status") or "") != "completed":
        return False, ""
    if bool(turn.get("external_closed")):
        return False, ""
    if bool(task_started) or int(task_mcp_calls or 0) > 0:
        return False, ""

    combined = f"{turn.get('reply') or ''}\n{turn.get('raw_reply') or ''}"
    for pat in _MCP_UNAVAILABLE_PATTERNS:
        if pat.search(combined):
            return True, f"reply_marker:{pat.pattern[:32]}"
    if turn.get("mention_chip_confirmed") is False:
        return True, "mention_chip_not_confirmed"
    if (
        str(turn.get("resolved_ui_mode") or "").strip().lower() == "task"
        and not is_resume
        and bool(turn.get("conversation_url"))
    ):
        return True, "task_turn_zero_mcp_calls"
    return False, ""


def _apply_mcp_zero_call_guard(
    ctx: _WorkerRuntime,
    turn: dict[str, Any],
    cbs: dict[str, Callable[..., Any]] | None = None,
) -> dict[str, Any]:
    """Convert false-positive completed mcp_duplex turns with zero MCP calls into explicit failure."""
    if ctx.exec_mode != "mcp_duplex" or str(turn.get("status") or "") != "completed" or bool(turn.get("external_closed")):
        return turn
    task_calls = int(ctx.live_prog.get("mcp_calls", 0) or 0)
    task_started = bool(ctx.live_prog.get("task_started", False))
    if cbs and callable(cbs.get("poll_gateway_progress")) and task_calls == 0 and not task_started:
        try:
            _, polled_calls, polled_started = cbs["poll_gateway_progress"]()
            task_calls = max(task_calls, int(polled_calls or 0))
            task_started = task_started or bool(polled_started)
        except Exception:
            pass
    bad, reason = _detect_mcp_tool_unavailable(
        turn,
        exec_mode=ctx.exec_mode,
        task_started=task_started,
        task_mcp_calls=task_calls,
        is_resume=ctx.is_resume_turn,
    )
    if not bad:
        return turn
    out = dict(turn)
    out.update({
        "status": "failed",
        "exit_code": 1,
        "error_code": "mcp_tool_unavailable",
        "error": f"MCP 双向模式执行失败（零网关调用，{reason}）：当前账号可能未挂载 @WinControl 扩展或工具不可用。",
    })
    return out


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
        if ctx.port and int(ctx.port) > 0:
            try:
                import cdp_protocol
                pref: list[str] = []
                cid = cdp_protocol.extract_conversation_id(page_url or "")
                if cid:
                    pref.append(cid)
                elif page_url:
                    pref.append(page_url)
                pref.extend(("/sorry/", "accounts.google.com", "gemini.google.com"))
                cdp_protocol.restore_chrome_window(
                    ctx.port,
                    preferred_url_substrings=tuple(pref),
                )
            except Exception as exc:
                _cli()._stderr_warn("restore_window_on_human", exc)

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
        task_calls = max(0, total_calls - int(ctx.initial_account_mcp_calls or 0))
        ctx.live_prog["mcp_calls"] = task_calls
        ctx.live_prog["task_started"] = started
        return (round(last_act, 1), task_calls, started)

    def _open_tab(force_new: bool) -> dict[str, Any]:
        if ctx.is_resume_turn:
            ctx.reused_warm_tab = False
            return _acquire_isolated_tab(
                ctx,
                gw,
                lambda _fn: _cli().cdp_driver.open_or_attach_conversation_tab(
                    ctx.port,
                    ctx.resume_conv_url,
                    authuser=ctx.authuser,
                    browser_mode=ctx.bmode,
                ),
                is_resume=True,
                force_new=force_new,
            )
        chosen = _acquire_isolated_tab(
            ctx,
            gw,
            lambda req_new: _cli().cdp_driver.open_or_reuse_gemini_tab(
                ctx.port,
                ctx.authuser,
                new_chat=True,
                browser_mode=ctx.bmode,
                force_new_tab=req_new,
            ),
            is_resume=False,
            force_new=bool(force_new),
            allow_warm_reuse=bool(ctx.allow_warm_reuse and not force_new),
        )
        ctx.reused_warm_tab = bool(isinstance(chosen, dict) and chosen.get("_reused_warm"))
        return chosen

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
        req_tool = str(ctx.tool_requested or "none").strip().lower()
        allow_tool_fb = bool(ctx.allow_tool_fallback)
        art_name = str(ctx.artifact_name or "").strip()
        raw_art_out = str(ctx.artifact_output_dir or task.get("output_dir") or "").strip()
        eff_out_dir = ctx.image_out_dir
        if eff_out_dir is None and raw_art_out:
            cand_out = Path(raw_art_out)
            if not cand_out.is_absolute():
                cand_out = ctx.effective_cwd / cand_out
            cand_resolved = cand_out.resolve(strict=False)
            if _cli().is_safe_output_dir(cand_resolved, app_dir=_cli().BASE_DIR):
                eff_out_dir = cand_resolved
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
            reset_to_new_chat=bool(ctx.reused_warm_tab and not ctx.is_resume_turn),
            expected_conversation_id=ctx.resume_exp_cid,
            media_mode=(ctx.exec_mode == "image_gen"),
            tool=req_tool,
            allow_tool_fallback=allow_tool_fb,
            artifact_name=art_name,
            output_dir=eff_out_dir,
            filename_stem=ctx.image_filename_stem,
            cwd=ctx.effective_cwd,
            expected_aspect=ctx.image_aspect,
            prefer_full_size=ctx.image_prefer_full,
            cdp_port=ctx.port,
            strict_non_image_attach=ctx.strict_non_image_attach,
            fallback_prompt_body=ctx.prompt_txt_fallback_body,
            allow_foreground=bool(ctx.show_browser),
            **({"require_mention_chip": True} if ctx.require_mention_chip else {}),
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
    """Bounded cross-account failover for zero-side-effect rate_limited, captcha/needs_login, or MCP-unavailable turns."""
    req_acc_name = str(task.get("account_id", "auto") or "auto")
    primary_turn = dict(turn)
    primary_status = str(primary_turn.get("status") or "").strip().lower()
    primary_err_cd = str(primary_turn.get("error_code") or "").strip().lower()

    gw_calls_for_failover = int(ctx.live_prog.get("mcp_calls", 0) or 0)
    task_started_for_failover = bool(ctx.live_prog.get("task_started", False))
    if ctx.exec_mode == "mcp_duplex" and gw_calls_for_failover == 0 and not task_started_for_failover:
        if primary_status in ("rate_limited", "needs_human") or (
            primary_status == "failed" and primary_err_cd in ("mcp_tool_unavailable", "mcp_extension_not_mounted")
        ):
            try:
                _, polled_calls, started_flag = cbs["poll_gateway_progress"]()
                gw_calls_for_failover = max(gw_calls_for_failover, int(polled_calls or 0))
                task_started_for_failover = task_started_for_failover or bool(started_flag)
            except Exception:
                gw_calls_for_failover = 1

    if not _cli().can_failover_after_turn_failure(
        requested_account=req_acc_name,
        is_resume=ctx.is_resume_turn,
        already_failed_over=False,
        turn=primary_turn,
        gateway_tool_calls=gw_calls_for_failover,
        task_started=task_started_for_failover,
    ):
        return turn

    tried_accounts: set[str] = {ctx.acc_id}
    skip_reasons: list[dict[str, str]] = []
    accounts_all = _cli().get_accounts(cfg)
    max_hops = max(1, len(accounts_all) - 1) if isinstance(accounts_all, list) and accounts_all else 1
    current_turn = primary_turn
    failed_over_any = False

    def _cooldown_failed_account(acc_id_cd: str, t_fail: dict[str, Any]) -> None:
        st_cd = str(t_fail.get("status") or "").strip().lower()
        ec_cd = str(t_fail.get("error_code") or "").strip().lower()
        if st_cd == "needs_human":
            h_cd = max(0, int(getattr(ctx, "human_captcha_cooldown_sec", 300) or 0))
            if h_cd > 0:
                try:
                    gw.set_cooldown(f"account:{acc_id_cd}", h_cd, ec_cd or "needs_human")
                except Exception:
                    pass
        elif ec_cd == "mcp_extension_not_mounted":
            try:
                gw.set_cooldown(f"account:{acc_id_cd}", 180, "mcp_extension_not_mounted")
            except Exception:
                pass
        elif ec_cd == "mcp_tool_unavailable":
            try:
                gw.set_cooldown(f"account:{acc_id_cd}", 120, "mcp_tool_unavailable")
            except Exception:
                pass

    for _hop in range(max_hops):
        alt_acc = _cli().select_failover_account(
            cfg,
            failed_account_id=ctx.acc_id,
            exec_mode=ctx.exec_mode,
            cooldowns=gw.list_cooldowns(),
            tunnel_online=tunnel_ok,
            exclude_account_ids=tried_accounts,
            skip_reasons=skip_reasons,
        )
        if alt_acc is None:
            break

        prev_acc_id = ctx.acc_id
        dcfg_fo = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        alt_acc_id = str(alt_acc.get("id", "default"))
        tried_accounts.add(alt_acc_id)

        acquire_fn = getattr(gw, "acquire_slot", None)
        if callable(acquire_fn):
            max_c_fo = max(1, int(dcfg_fo.get("max_concurrent_per_account", _cli().task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT) or _cli().task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT))
            ok_slot_fo, slot_fo = acquire_fn(ctx.task_id, alt_acc_id, max_concurrent=max_c_fo, wait_timeout_sec=0.0)
            if not ok_slot_fo and isinstance(slot_fo, dict) and slot_fo.get("error_code") == "account_concurrency_limit":
                msg_sk = f"备用账号 {alt_acc_id} 已达并发上限 ({slot_fo.get('active_count')}/{slot_fo.get('max_concurrent')})，跳过切换。"
                emit_notice(msg_sk)
                skip_reasons.append({"account_id": alt_acc_id, "reason": "account_concurrency_limit"})
                continue

        ok_alt_ch, alt_ch_msg = _cli()._ensure_account_chrome(gw, alt_acc, chrome_path=chrome_path, visible=False)
        if not ok_alt_ch:
            emit_notice(f"备用账号 {alt_acc_id} 浏览器未就绪，跳过切换：{alt_ch_msg}")
            skip_reasons.append({"account_id": alt_acc_id, "reason": "chrome_not_ready"})
            continue

        _cooldown_failed_account(prev_acc_id, current_turn)
        failed_over_any = True
        ctx.acc = alt_acc
        ctx.acc_id = alt_acc_id
        ctx.port = int(alt_acc.get("cdp_port", 9222) or 9222)
        ctx.authuser = alt_acc.get("authuser")
        ctx.bmode = str(alt_acc.get("browser_mode", "managed_profile") or "managed_profile")
        if ctx.exec_mode == "mcp_duplex":
            ctx.mention_app = str(alt_acc.get("app_mention", "WinControl") or "WinControl").lstrip("@")
            ctx.require_mention_chip = True
        ctx.initial_account_mcp_calls = _snapshot_account_mcp_calls(gw, ctx.acc, ctx.acc_id)
        ctx.live_prog["mcp_calls"] = 0
        ctx.live_prog["task_started"] = False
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
        fail_reason_lbl = primary_err_cd or primary_status
        emit_notice(f"账号 {prev_acc_id} 触发 {fail_reason_lbl}（已确认零副作用），自动切换备用账号 {ctx.acc_id} 接力执行。")
        stderr_fn(f"account_failover task={ctx.task_id} from={prev_acc_id} to={ctx.acc_id} mode={ctx.exec_mode} reason={fail_reason_lbl}")

        current_turn = _cli()._run_turn_with_self_heal(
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
            close_tab_fn=lambda tb: (_cli().cdp_protocol._default_close_tab_http(ctx.port, str(tb.get("id") or "")) if tb.get("id") else None),
        )
        current_turn = _apply_mcp_zero_call_guard(ctx, current_turn, cbs)
        current_turn["account_failover_from"] = prev_acc_id
        if current_turn.get("status") == "completed":
            return current_turn

        alt_err_cd = str(current_turn.get("error_code") or "").strip().lower()
        alt_status = str(current_turn.get("status") or "").strip().lower()
        if alt_err_cd in ("mcp_extension_not_mounted", "mcp_tool_unavailable"):
            skip_reasons.append({"account_id": alt_acc_id, "reason": alt_err_cd})
            emit_notice(f"备用账号 {alt_acc_id} 未能接力（{alt_err_cd}），继续检查其他候选账号。")
            continue
        if alt_status == "needs_human" and alt_err_cd in ("", "captcha", "needs_login"):
            skip_reasons.append({"account_id": alt_acc_id, "reason": alt_err_cd or "needs_human"})
            continue
        break

    if skip_reasons:
        # Preserve primary needs_human (exit_code=4) when backup was only skipped for missing MCP extension / readiness
        if primary_status == "needs_human" and (
            not failed_over_any
            or str(current_turn.get("error_code") or "").strip().lower() in ("mcp_extension_not_mounted", "mcp_tool_unavailable")
        ):
            out = dict(primary_turn)
        else:
            out = dict(current_turn)
        out["failover_skipped"] = skip_reasons
        reason_txt = "；".join(f"{r['account_id']}: {r['reason']}" for r in skip_reasons)
        base_err = str(out.get("error") or "").strip()
        out["error"] = f"{base_err}（备用账号已跳过：{reason_txt}）" if base_err else f"备用账号已跳过：{reason_txt}"
        return out
    return current_turn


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
    raw_imgs = list(turn.get("images") or [])
    if not raw_imgs:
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
    saved_imgs: list[dict[str, Any]] = []
    any_degraded = bool(turn.get("degraded_thumbnail", False))
    top_dl_source = str(turn.get("download_source") or "").strip()
    for im in raw_imgs:
        if isinstance(im, dict):
            im_copy = dict(im)
            if "download_source" not in im_copy and top_dl_source:
                im_copy["download_source"] = top_dl_source
            if "degraded_thumbnail" not in im_copy and turn.get("degraded_thumbnail") is not None:
                im_copy["degraded_thumbnail"] = bool(turn.get("degraded_thumbnail"))
            if im_copy.get("degraded_thumbnail"):
                any_degraded = True
            saved_imgs.append(im_copy)
        else:
            saved_imgs.append(im)
    used_eng = "flow" if str(turn.get("engine_used") or "").strip().lower() == "flow" else "gemini"
    gw.media_guard("success", account_id=ctx.acc_id, engine=used_eng)
    manifest_path_str = ""
    if not bool(task.get("no_manifest", False)) and ctx.image_out_dir is not None:
        try:
            m_path, _ = _cli().media_store.update_storyboard_manifest(
                ctx.image_out_dir,
                cwd=ctx.effective_cwd,
                task_id=ctx.task_id,
                images=saved_imgs,
                media_type="image",
                engine=str(turn.get("engine_used") or "gemini_web"),
                estimated_credits=turn.get("quoted_credits"),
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
    img_paths = [str(im.get("path", "")) for im in saved_imgs if isinstance(im, dict) and im.get("path")]
    first_dim = f"{saved_imgs[0].get('width', 0)}x{saved_imgs[0].get('height', 0)}" if isinstance(saved_imgs[0], dict) else "0x0"
    degraded_tag = " [degraded_thumbnail]" if any_degraded else ""
    img_summary = f"已生成 {len(saved_imgs)} 张图片 ({first_dim}){degraded_tag}，保存至：{', '.join(img_paths)}"
    done_payload: dict[str, Any] = {
        "task_id": ctx.task_id,
        "status": "completed",
        "summary": img_summary,
        "full_markdown": f"# WinControl 出图结果 ({ctx.task_id})\n\n" + "\n".join(f"- `{p}`" for p in img_paths) + (f"\n\n## Gemini 附言\n\n{turn.get('reply', '')}" if turn.get("reply") else ""),
        "files_changed": img_paths,
        "images": saved_imgs,
        "manifest_path": manifest_path_str,
        "image_tool_activated": turn.get("image_tool_activated"),
        **_cli().task_bus.extract_media_meta(
            {**turn, "engine_used": str(turn.get("engine_used") or "gemini_web"), "next_action": str(turn.get("next_action") or "none")},
            include_baseline=False,
        ),
        "exit_code": 0,
    }
    if any_degraded:
        done_payload["degraded_thumbnail"] = True
    gw.report_done(done_payload)
    stderr_fn(f"completed task={ctx.task_id} mode=image_gen engine={turn.get('engine_used', 'gemini_web')} images={len(saved_imgs)} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s")
    return 0


def _make_flow_callbacks(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    gw: _cli().GatewayClient,
    *,
    media_kind: str,
    out_dir: Path | None,
    filename_stem: str,
    default_model: str,
    stderr_fn: Callable[[str], None],
) -> tuple[
    Callable[[], None],
    Callable[[str], None],
    Callable[[list[str]], None],
    Callable[[str], None],
    Callable[[dict[str, Any]], None],
    Callable[[], None],
]:
    """Unified Flow lifecycle callbacks shared by both image and video branches."""
    flow_conv_holder: list[str] = [""]
    flow_baseline_holder: list[list[str] | None] = [None]
    flow_baseline_captured: list[bool] = [False]
    ctx.last_engine_used = "flow"
    ctx.last_submit_state = "NotSent"
    ctx.last_charged = "no"
    gw.update_task({
        "task_id": ctx.task_id,
        "engine_used": "flow",
        "submit_state": "NotSent",
        "baseline_captured": False,
    })

    def _sync_pending_receipt() -> None:
        url = flow_conv_holder[0]
        if not url:
            return
        try:
            _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).record_pending(
                task_id=ctx.task_id,
                account_id=ctx.acc_id,
                conversation_url=url,
                cwd=str(ctx.effective_cwd),
                output_dir=str(out_dir or ""),
                filename=filename_stem,
                aspect=ctx.image_aspect,
                prompt=str(task.get("prompt", "") or ""),
                media_kind=media_kind,
                baseline_media_urls=flow_baseline_holder[0],
                baseline_captured=flow_baseline_captured[0],
                submit_state=ctx.last_submit_state,
                engine_used="flow",
            )
        except Exception as exc:
            _cli()._stderr_warn(f"flow_{media_kind}_record_pending", exc)

    def _on_hb() -> None:
        gw.update_task({"task_id": ctx.task_id, "heartbeat": True})
        now_m = time.monotonic()
        if (now_m - float(ctx.live_prog.get("last_stderr_mono", 0.0))) >= 30.0:
            ctx.live_prog["last_stderr_mono"] = now_m
            elapsed = int(now_m - ctx.exec_started_mono)
            mdl = str(ctx.live_prog.get("model") or default_model)
            stderr_fn(f"running task={ctx.task_id} elapsed={elapsed}s engine=flow model={mdl}")

    def _on_conv(url: str) -> None:
        if not url:
            return
        flow_conv_holder[0] = url
        gw.update_task({"task_id": ctx.task_id, "conversation_url": url, "engine_used": "flow"})
        try:
            import cdp_flow

            if cdp_flow._is_flow_project_url(url):
                cdp_flow.save_dedicated_flow_project_url(_cli().RUNTIME_DIR, ctx.acc_id, url)
        except Exception as exc:
            _cli()._stderr_warn("flow_save_dedicated_workspace", exc)
        _sync_pending_receipt()

    def _on_baseline(urls: list[str]) -> None:
        clean = [str(u) for u in list(urls or [])[:200] if u]
        flow_baseline_holder[0] = clean
        flow_baseline_captured[0] = True
        gw.update_task({"task_id": ctx.task_id, "baseline_media_urls": clean, "baseline_captured": True})
        _sync_pending_receipt()

    def _on_submit_state(st: str) -> None:
        st_s = str(st or "").strip()
        if not st_s:
            return
        ctx.last_submit_state = st_s
        if st_s == "Indeterminate" and media_kind == "video":
            ctx.last_charged = "maybe"
        elif st_s in ("NotSent", "RefusedNotBilled"):
            ctx.last_charged = "no"
        gw.update_task({"task_id": ctx.task_id, "submit_state": st_s})
        _sync_pending_receipt()

    def _record_completed_claims(turn: dict[str, Any]) -> None:
        keys = list(turn.get("claimed_media_urls") or [])
        if not keys and not flow_conv_holder[0]:
            return
        try:
            _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).mark_harvested(
                ctx.task_id,
                images=turn.get("images") if media_kind == "image" else None,
                videos=turn.get("videos") if media_kind == "video" else None,
                claimed_asset_keys=keys,
                conversation_url=str(turn.get("conversation_url") or flow_conv_holder[0]),
                media_kind=media_kind,
            )
        except Exception as exc:
            _cli()._stderr_warn(f"flow_{media_kind}_mark_harvested", exc)

    def _clear_pending_receipt() -> None:
        try:
            _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).clear_receipt(ctx.task_id)
        except Exception as exc:
            _cli()._stderr_warn(f"flow_{media_kind}_clear_pending", exc)

    return _on_hb, _on_conv, _on_baseline, _on_submit_state, _record_completed_claims, _clear_pending_receipt


def _close_cdp_tab_best_effort(port: int, tab: dict[str, Any] | None) -> bool:
    """Best-effort close a temporary Chrome tab via CDP Target.closeTarget (with /json/close fallback)."""
    if not isinstance(tab, dict):
        return False
    target_id = str(tab.get("id") or "").strip()
    ws_url = str(tab.get("webSocketDebuggerUrl") or "").strip()
    if not target_id:
        return False
    if ws_url:
        cdp = None
        try:
            import cdp_protocol

            cdp = cdp_protocol.CdpClient(ws_url, timeout=3.0)
            cdp.call("Target.closeTarget", {"targetId": target_id}, timeout=3.0)
            return True
        except Exception:
            pass
        finally:
            if cdp is not None:
                try:
                    cdp.close()
                except Exception:
                    pass
    if port and int(port) > 0:
        try:
            import urllib.request

            req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/json/close/{target_id}", method="GET")
            with urllib.request.urlopen(req, timeout=2.0):
                return True
        except Exception:
            pass
    return False


def _try_flow_image_turn(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    gw: _cli().GatewayClient,
    stderr_fn: Callable[[str], None],
    emit_notice: Callable[[str], None],
) -> tuple[dict[str, Any] | None, str]:
    """Attempt Flow image generation. Returns (turn_dict, '') if terminal, or (None, fallback_reason) to fall back to Gemini Web."""
    import cdp_flow

    _on_hb, _on_conv, _on_baseline, _on_submit_state, _record_claims, _clear_pending_receipt = _make_flow_callbacks(
        ctx,
        task,
        gw,
        media_kind="image",
        out_dir=ctx.image_out_dir,
        filename_stem=ctx.image_filename_stem,
        default_model="Nano Banana 3",
        stderr_fn=stderr_fn,
    )

    acquired_tab: dict[str, Any] | None = None
    try:
        dedicated_url = cdp_flow.load_dedicated_flow_project_url(_cli().RUNTIME_DIR, ctx.acc_id)
        acquired_tab = _acquire_isolated_tab(
            ctx,
            gw,
            lambda req_new: cdp_flow.open_or_reuse_flow_tab(ctx.port, project_url=dedicated_url, force_new_tab=req_new),
            is_resume=False,
            force_new=True,
        )
        ws_url = str(acquired_tab.get("webSocketDebuggerUrl") or "") if isinstance(acquired_tab, dict) else ""
        if not ws_url:
            reason = "flow_ui_unavailable"
            if ctx.image_engine_policy == "flow_first":
                emit_notice(f"Google Flow 标签页未就绪 ({reason})，自动回退 Gemini 网页版继续出图。")
                return None, reason
            return {
                "status": "failed",
                "exit_code": 1,
                "engine_used": "flow",
                "error_code": reason,
                "submit_state": "NotSent",
                "charged": "no",
                "next_action": "retry",
                "error": "无法打开 Google Flow 标签页（flow_ui_unavailable）",
            }, ""
        claimed_keys: set[str] = set()
        if dedicated_url:
            try:
                claimed_keys = _cli().media_store.MediaReceiptStore(_cli().RUNTIME_DIR).get_claimed_asset_keys(
                    conversation_url=dedicated_url,
                    exclude_task_id=ctx.task_id,
                )
            except Exception as exc:
                _cli()._stderr_warn("flow_claimed_keys", exc)
        raw_task_prompt = str(task.get("prompt", "") or "").strip()
        flow_prompt = (
            _cli()._build_image_generation_prompt(
                raw_task_prompt,
                aspect=ctx.image_aspect,
                style=ctx.image_style,
                no_text=ctx.image_no_text,
                include_aspect_hint=False,
            )
            if raw_task_prompt
            else ctx.web_prompt
        )
        turn = cdp_flow.run_flow_image_turn(
            ws_url=ws_url,
            prompt=flow_prompt,
            attach_files=ctx.all_attaches or None,
            model=ctx.model_override or "Nano Banana 3",
            aspect=ctx.image_aspect or "16:9",
            resolution=ctx.image_resolution or "2k",
            count=max(1, min(4, int(ctx.image_count or 1))),
            output_dir=ctx.image_out_dir,
            filename_stem=ctx.image_filename_stem,
            cwd=ctx.effective_cwd,
            max_credits=0,
            timeout_sec=float(ctx.strategy.get("max_wait_sec", 240.0) or 240.0),
            task_id=ctx.task_id,
            dedicated_project_url=dedicated_url,
            create_dedicated=True,
            allow_foreground=bool(ctx.show_browser),
            exclude_claimed_keys=claimed_keys,
            on_heartbeat=_on_hb,
            on_conversation_url=_on_conv,
            on_baseline_media=_on_baseline,
            on_submit_state=_on_submit_state,
        )
    except Exception as exc:
        _clear_pending_receipt()
        err_code = "flow_ui_unavailable"
        if ctx.image_engine_policy == "flow_first":
            emit_notice(f"Google Flow 调用异常 ({exc})，自动回退 Gemini 网页版继续出图。")
            return None, err_code
        return {
            "status": "failed",
            "exit_code": 1,
            "engine_used": "flow",
            "error_code": err_code,
            "submit_state": ctx.last_submit_state or "NotSent",
            "charged": ctx.last_charged or "no",
            "next_action": "retry",
            "error": f"Google Flow 出图异常：{exc}",
        }, ""
    finally:
        if isinstance(acquired_tab, dict) and (acquired_tab.get("id") or acquired_tab.get("webSocketDebuggerUrl")):
            try:
                _close_cdp_tab_best_effort(ctx.port, acquired_tab)
            except Exception:
                pass
            rel_tab_fn = getattr(gw, "release_tab_lease", None)
            if callable(rel_tab_fn):
                try:
                    rel_tab_fn(ctx.task_id)
                except Exception:
                    pass

    turn.setdefault("engine_used", "flow")
    ctx.last_engine_used = str(turn.get("engine_used") or "flow")
    if turn.get("submit_state"):
        _on_submit_state(str(turn["submit_state"]))
    if turn.get("charged"):
        ctx.last_charged = str(turn["charged"])
    upd_flow: dict[str, Any] = {"task_id": ctx.task_id, **_cli().task_bus.extract_media_meta(turn, include_baseline=True)}
    if turn.get("resolved_model"):
        ctx.live_prog["model"] = str(turn["resolved_model"])
        upd_flow["resolved_model"] = str(turn["resolved_model"])
    if turn.get("conversation_url"):
        upd_flow["conversation_url"] = str(turn["conversation_url"])
    if turn.get("error_code"):
        upd_flow["error_code"] = str(turn["error_code"])
    gw.update_task(upd_flow)

    if turn.get("status") == "completed":
        if not turn.get("dry_run"):
            _record_claims(turn)
        else:
            _clear_pending_receipt()
        return turn, ""

    err_code = str(turn.get("error_code") or "").strip()
    submit_state = str(turn.get("submit_state") or "").strip()
    will_fallback = ctx.image_engine_policy == "flow_first" and err_code in FLOW_FALLBACK_ERROR_CODES

    # Only keep pending receipt if actually submitted and timed out / indeterminate
    if will_fallback or submit_state in ("NotSent", "RefusedNotBilled"):
        _clear_pending_receipt()

    if will_fallback:
        emit_notice(f"Google Flow 不可用 ({err_code})，透明回退 Gemini 网页版继续出图。")
        stderr_fn(f"image_fallback task={ctx.task_id} from=flow to=gemini_web reason={err_code}")
        return None, err_code

    if ctx.image_engine_policy == "flow_only" and err_code in FLOW_FALLBACK_ERROR_CODES:
        base_err = str(turn.get("error") or "").strip()
        hint = "（当前画图引擎配置为仅用 Flow [flow_only]，未自动回退 Gemini 网页版；如需失败自动回退请在「系统设置 -> 画图、视频与看图」切换为「优先用 Flow，不可用自动回退 Gemini」。）"
        if "flow_only" not in base_err:
            turn["error"] = f"{base_err}{hint}"

    return turn, ""


def _execute_video_gen_branch(
    ctx: _WorkerRuntime,
    task: dict[str, Any],
    args: argparse.Namespace,
    dcfg: dict[str, Any],
    gw: _cli().GatewayClient,
    validated_attaches: list[Path],
    stderr_fn: Callable[[str], None],
) -> int:
    """Execute `video_gen` mode with fail-closed budget & no-retry guards."""
    raw_out = str(task.get("output_dir") or dcfg.get("video_output_dir") or "").strip()
    if raw_out:
        cand_out = Path(raw_out)
        if not cand_out.is_absolute():
            cand_out = ctx.effective_cwd / cand_out
    else:
        cand_out = ctx.effective_cwd / "outputs" / "wincontrol_videos"
    ctx.video_out_dir = cand_out.resolve(strict=False)
    if not _cli().is_safe_output_dir(ctx.video_out_dir, app_dir=_cli().BASE_DIR):
        raise RuntimeError(f"非法的视频保存目录（安全拦截）：{ctx.video_out_dir}；请指定工程内的合法子目录。")
    ctx.video_filename_stem = str(task.get("filename") or "").strip() or ctx.task_id

    policy = ctx.video_engine_policy
    if policy == "off":
        msg = (
            "自动生视频当前已关闭（video_engine='off'）。"
            "请在控制台「系统设置 -> 画图、视频与看图」开启生视频引擎，或在命令中显式传入 `--engine gemini` 或 `--engine flow`。"
        )
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "failed",
            "error_code": "video_engine_disabled",
            "submit_state": "NotSent",
            "charged": "no",
            "next_action": "enable_video_engine",
            "error": msg,
            "exit_code": 2,
        })
        return 2

    def _on_hb() -> None:
        gw.update_task({"task_id": ctx.task_id, "heartbeat": True})

    def _on_conv(url: str) -> None:
        if url:
            gw.update_task({"task_id": ctx.task_id, "conversation_url": url})

    flow_on_submit_state: Callable[[str], None] | None = None
    flow_record_claims: Callable[[dict[str, Any]], None] | None = None
    flow_clear_pending: Callable[[], None] | None = None
    prompt_txt = str(task.get("prompt") or "").strip()
    timeout_v = float(getattr(args, "max_wait_sec", None) or 360.0)

    if policy == "gemini_web_first":
        import cdp_media

        tab = _acquire_isolated_tab(
            ctx,
            gw,
            lambda req_new: _cli().cdp_driver.open_or_reuse_gemini_tab(
                ctx.port,
                ctx.authuser,
                new_chat=True,
                browser_mode=ctx.bmode,
                force_new_tab=req_new,
            ),
            is_resume=False,
            force_new=True,
        )
        ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise RuntimeError("无法打开 Gemini 网页标签页执行生视频")
        all_att = list(validated_attaches)
        if ctx.video_image_start and ctx.video_image_start not in all_att:
            all_att.insert(0, ctx.video_image_start)
        turn = cdp_media.run_gemini_video_turn(
            ws_url=ws_url,
            prompt=prompt_txt,
            attach_files=all_att or None,
            output_dir=ctx.video_out_dir,
            filename_stem=ctx.video_filename_stem,
            cwd=ctx.effective_cwd,
            timeout_sec=timeout_v,
            task_id=ctx.task_id,
            on_heartbeat=_on_hb,
            on_conversation_url=_on_conv,
        )
        if turn.get("error_code") == "gemini_5h_rate_limited":
            # Never silently switch to credit-spending Flow; return explicit command for user confirmation
            hint_cmd = (
                f'wincontrol video --engine flow --model {ctx.video_model} '
                f'--max-credits {ctx.video_max_credits} --no-spend --cwd "{ctx.effective_cwd}" --task "..."'
            )
            err_msg = (
                f"{turn.get('error') or 'Gemini 网页版已触发 5 小时生视频算力限流（0 积分，未扣费）。'} "
                f"出于防误扣积分保护，未自动切换至 Google Flow。如需改用 Flow，请先用 `--no-spend` 查价或显式传 `--engine flow --confirm-credits <N>`：{hint_cmd}"
            )
            gw.report_done({
                "task_id": ctx.task_id,
                "status": "rate_limited",
                "error_code": "gemini_5h_rate_limited",
                "engine_used": "gemini_web",
                "submit_state": "NotSent",
                "quoted_credits": 0,
                "charged": "no",
                "next_action": "wait_or_switch_flow",
                "error": err_msg,
                "next_steps": hint_cmd,
                "exit_code": 15,
            })
            return 15
    else:
        import cdp_flow

        _v_hb, _v_conv, _v_base, flow_on_submit_state, flow_record_claims, flow_clear_pending = _make_flow_callbacks(
            ctx,
            task,
            gw,
            media_kind="video",
            out_dir=ctx.video_out_dir,
            filename_stem=ctx.video_filename_stem,
            default_model=ctx.video_model,
            stderr_fn=stderr_fn,
        )
        dedicated_url = cdp_flow.load_dedicated_flow_project_url(_cli().RUNTIME_DIR, ctx.acc_id)
        tab = _acquire_isolated_tab(
            ctx,
            gw,
            lambda req_new: cdp_flow.open_or_reuse_flow_tab(ctx.port, project_url=dedicated_url, force_new_tab=req_new),
            is_resume=False,
            force_new=True,
        )
        ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise RuntimeError("无法打开 Google Flow 标签页执行生视频")
        turn = cdp_flow.run_flow_video_turn(
            ws_url=ws_url,
            prompt=prompt_txt,
            model=ctx.video_model,
            aspect=ctx.image_aspect or "16:9",
            resolution=ctx.video_resolution,
            count=1,
            image_start=ctx.video_image_start,
            image_end=ctx.video_image_end,
            ingredients=validated_attaches or None,
            output_dir=ctx.video_out_dir,
            filename_stem=ctx.video_filename_stem,
            cwd=ctx.effective_cwd,
            max_credits=ctx.video_max_credits,
            confirm_credits=ctx.video_confirm_credits,
            confirm_before_spend=ctx.video_confirm_before_spend,
            no_spend=ctx.video_no_spend,
            timeout_sec=timeout_v,
            task_id=ctx.task_id,
            dedicated_project_url=dedicated_url,
            create_dedicated=True,
            on_heartbeat=_v_hb,
            on_conversation_url=_v_conv,
            on_baseline_media=_v_base,
            on_submit_state=flow_on_submit_state,
        )

    # Persist metadata via single-source-of-truth helper
    if turn.get("submit_state"):
        if flow_on_submit_state:
            flow_on_submit_state(str(turn["submit_state"]))
        else:
            ctx.last_submit_state = str(turn["submit_state"])
    if turn.get("charged"):
        ctx.last_charged = str(turn["charged"])
    if turn.get("engine_used"):
        ctx.last_engine_used = str(turn["engine_used"])
    upd_v: dict[str, Any] = {"task_id": ctx.task_id, **_cli().task_bus.extract_media_meta(turn, include_baseline=True)}
    if turn.get("conversation_url"):
        upd_v["conversation_url"] = str(turn["conversation_url"])
    if turn.get("resolved_model"):
        upd_v["resolved_model"] = str(turn["resolved_model"])
    if len(upd_v) > 1:
        gw.update_task(upd_v)

    # Dry-run quote (`--no-spend`)
    if turn.get("dry_run") and turn.get("status") == "completed":
        if flow_clear_pending:
            flow_clear_pending()
        q_val = turn.get("quoted_credits")
        bal_val = turn.get("credit_balance")
        summary = f"只读报价演练完成（未点击生成，0 扣费）：预计消耗 {q_val} 积分，当前余额 {bal_val}。"
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "completed",
            "summary": summary,
            **_cli().task_bus.extract_media_meta(
                {**turn, "engine_used": turn.get("engine_used", "flow"), "charged": "no", "next_action": str(turn.get("next_action") or "confirm_or_run"), "dry_run": True},
                include_baseline=False,
            ),
            "exit_code": 0,
        })
        return 0

    # Non-completed (never auto-retry if INDETERMINATE / charged == "maybe")
    if turn.get("status") != "completed":
        err_code = str(turn.get("error_code") or "video_gen_failed")
        charged = str(turn.get("charged") or "no")
        submit_state = str(turn.get("submit_state") or "")
        if flow_clear_pending and submit_state in ("NotSent", "RefusedNotBilled"):
            flow_clear_pending()
        exit_c = 2 if err_code == "credit_guard_blocked" else int(turn.get("exit_code", 1) or 1)
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "failed",
            "error_code": err_code,
            **_cli().task_bus.extract_media_meta(
                {
                    **turn,
                    "engine_used": turn.get("engine_used", policy),
                    "submit_state": submit_state,
                    "charged": charged,
                    "next_action": str(turn.get("next_action") or ("reconcile" if charged == "maybe" else "retry")),
                },
                include_baseline=True,
            ),
            "error": str(turn.get("error") or "视频生成失败"),
            "exit_code": exit_c,
        })
        return exit_c

    if flow_record_claims:
        flow_record_claims(turn)

    saved_vids = list(turn.get("videos") or [])
    manifest_path_str = ""
    if saved_vids and not bool(task.get("no_manifest", False)) and ctx.video_out_dir is not None:
        try:
            m_path, _ = _cli().media_store.update_storyboard_manifest(
                ctx.video_out_dir,
                cwd=ctx.effective_cwd,
                task_id=ctx.task_id,
                videos=saved_vids,
                media_type="video",
                engine=str(turn.get("engine_used") or policy),
                estimated_credits=turn.get("quoted_credits"),
                prompt_summary=prompt_txt,
                aspect=ctx.image_aspect,
                conversation_url=str(turn.get("conversation_url") or ""),
            )
            manifest_path_str = str(m_path)
        except Exception as exc:
            _cli()._stderr_warn("storyboard_manifest_video", exc)

    vid_paths = [str(v.get("path", "")) for v in saved_vids if v.get("path")]
    vid_summary = f"已生成 {len(saved_vids)} 个视频（引擎：{turn.get('engine_used', policy)}），保存至：{', '.join(vid_paths)}"
    gw.report_done({
        "task_id": ctx.task_id,
        "status": "completed",
        "summary": vid_summary,
        "full_markdown": f"# WinControl 生视频结果 ({ctx.task_id})\n\n" + "\n".join(f"- `{p}`" for p in vid_paths),
        "files_changed": vid_paths,
        "videos": saved_vids,
        "manifest_path": manifest_path_str,
        "engine_used": turn.get("engine_used", policy),
        "quoted_credits": turn.get("quoted_credits"),
        "charged": str(turn.get("charged") or "no"),
        "exit_code": 0,
    })
    stderr_fn(f"completed task={ctx.task_id} mode=video_gen engine={turn.get('engine_used', policy)} videos={len(saved_vids)} elapsed={int(time.monotonic() - ctx.exec_started_mono)}s")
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

    turn = _apply_mcp_zero_call_guard(ctx, turn)
    if turn.get("status") != "completed":
        err_rc = int(turn.get("exit_code") or 1)
        gw.report_done({
            "task_id": ctx.task_id,
            "status": "failed",
            "error_code": str(turn.get("error_code") or "mcp_tool_unavailable"),
            "error": str(turn.get("error") or "MCP 双向模式执行失败"),
            "exit_code": err_rc,
        })
        return err_rc

    if not turn.get("external_closed"):
        done_payload: dict[str, Any] = {
            "task_id": ctx.task_id,
            "status": "completed",
            "summary": str(turn.get("reply", "")),
            "full_markdown": str(turn.get("raw_reply") or turn.get("reply") or ""),
            "files_changed": files_changed,
            "exit_code": 0,
        }
        for extra_k in ("tool_requested", "tool_used", "tool_fallback_reason", "artifacts", "sources"):
            if extra_k in turn and turn.get(extra_k) not in (None, ""):
                done_payload[extra_k] = turn[extra_k]
        gw.report_done(done_payload)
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
    max_concurrent = max(
        1,
        int(
            dcfg.get("max_concurrent_per_account", _cli().task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT)
            or _cli().task_bus.DEFAULT_MAX_CONCURRENT_PER_ACCOUNT
        ),
    )
    wait_slot_timeout = max(0.0, float(dcfg.get("concurrency_wait_timeout_sec", 0) or 0))
    acquire_slot_fn = getattr(gw, "acquire_slot", None)
    if callable(acquire_slot_fn):
        ok_slot, slot_res = acquire_slot_fn(
            task_id, acc_id, max_concurrent=max_concurrent, wait_timeout_sec=wait_slot_timeout
        )
        if not ok_slot and isinstance(slot_res, dict) and slot_res.get("error_code") == "account_concurrency_limit":
            gw.report_done({
                "task_id": task_id,
                "status": "failed",
                "error_code": "account_concurrency_limit",
                "error": str(slot_res.get("message") or slot_res.get("error") or f"账号 '{acc_id}' 已达并发上限"),
                "exit_code": 16,
            })
            return 16
        # Inter-task pacing gate (non-resume, non-media web turns only)
        if (
            ok_slot
            and isinstance(slot_res, dict)
            and exec_mode not in ("image_gen", "video_gen")
            and not str(getattr(args, "resume_url", "") or "").strip()
        ):
            pace_wait = float(slot_res.get("pace_wait_sec") or 0.0)
            min_iv = float(slot_res.get("min_task_interval_sec") or dcfg.get("min_task_interval_sec", 25) or 0.0)
            if pace_wait > 0.0:
                import random as _rnd

                jitter = _rnd.uniform(0.0, min(8.0, max(0.0, min_iv) * 0.25))
                wait_s = min(300.0, pace_wait + jitter)
                sys.stderr.write(
                    f"[wincontrol] pacing wait {wait_s:.1f}s for account={acc_id} (min_task_interval_sec={min_iv:g})\n"
                )
                sys.stderr.flush()
                rem_w = wait_s
                while rem_w > 0.0:
                    step = min(0.5, rem_w)
                    time.sleep(step)
                    rem_w -= step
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
        image_count=max(1, min(4, int(getattr(args, "count", 1) or 1))),
        image_resolution=str(getattr(args, "resolution", "") or "").strip().lower(),
        model_override=str(getattr(args, "model", "") or "").strip(),
        is_resume_turn=bool(resume_conv_url and resume_exp_cid),
        resume_conv_url=resume_conv_url,
        resume_exp_cid=resume_exp_cid,
        image_engine_policy=_resolve_image_engine_policy(args, dcfg, bool(resume_conv_url and resume_exp_cid)),
        video_engine_policy=_resolve_video_engine_policy(args, dcfg),
        video_model=_normalize_flow_video_model_and_res(str(getattr(args, "model", "") or ""), dcfg)[0],
        video_resolution=_normalize_flow_video_model_and_res(str(getattr(args, "model", "") or ""), dcfg)[1],
        video_max_credits=int(
            getattr(args, "max_credits", None)
            if getattr(args, "max_credits", None) is not None
            else (dcfg.get("flow_video_max_credits", 30) or 30)
        ),
        video_confirm_credits=getattr(args, "confirm_credits", None),
        video_confirm_before_spend=bool(dcfg.get("flow_video_confirm_before_spend", True)),
        video_no_spend=bool(getattr(args, "no_spend", False)),
        tool_requested=str(getattr(args, "tool", "none") or "none").strip().lower(),
        allow_tool_fallback=bool(getattr(args, "allow_tool_fallback", False)),
        artifact_name=str(getattr(args, "artifact_name", "") or "").strip(),
        artifact_output_dir=str(getattr(args, "output_dir", "") or "").strip(),
        show_browser=bool(getattr(args, "show_browser", False) or dcfg.get("show_browser_window", False)),
        allow_warm_reuse=bool(
            dcfg.get("reuse_idle_tab", True)
            and exec_mode not in ("image_gen", "video_gen")
            and not str(getattr(args, "resume_url", "") or "").strip()
        ),
        human_captcha_cooldown_sec=max(
            0,
            int(
                dcfg.get("human_captcha_cooldown_sec", 300)
                if dcfg.get("human_captcha_cooldown_sec") is not None
                else 300
            ),
        ),
    )

    try:
        ok_ch, ch_msg = _cli()._ensure_account_chrome(gw, ctx.acc, chrome_path=chrome_path, visible=bool(ctx.show_browser))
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
        if exec_mode == "video_gen":
            raw_start = str(getattr(args, "image_start", "") or "").strip()
            raw_end = str(getattr(args, "image_end", "") or "").strip()
            if raw_start:
                st_list = _cli().cdp_driver.validate_attach_files(
                    [raw_start],
                    allowed_roots=eff_attach_roots,
                    app_dir=_cli().BASE_DIR,
                    redactor=redactor,
                    attach_any=bool(getattr(args, "attach_any", False)),
                )
                ctx.video_image_start = st_list[0] if st_list else None
            if raw_end:
                end_list = _cli().cdp_driver.validate_attach_files(
                    [raw_end],
                    allowed_roots=eff_attach_roots,
                    app_dir=_cli().BASE_DIR,
                    redactor=redactor,
                    attach_any=bool(getattr(args, "attach_any", False)),
                )
                ctx.video_image_end = end_list[0] if end_list else None
            return _execute_video_gen_branch(ctx, task, args, dcfg, gw, validated_attaches, _stderr_progress)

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
        ctx.initial_account_mcp_calls = _snapshot_account_mcp_calls(gw, ctx.acc, ctx.acc_id) if exec_mode == "mcp_duplex" else 0
        cbs = _make_worker_callbacks(ctx, task, gw, human_grace_sec, _stderr_progress)

        fallback_reason = ""
        turn: dict[str, Any] | None = None
        if exec_mode == "image_gen" and ctx.image_engine_policy in ("flow_first", "flow_only"):
            turn, fallback_reason = _try_flow_image_turn(ctx, task, gw, _stderr_progress, _emit_notice)

        if turn is None:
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
                close_tab_fn=lambda tb: (_cli().cdp_protocol._default_close_tab_http(ctx.port, str(tb.get("id") or "")) if tb.get("id") else None),
            )
            turn = _apply_mcp_zero_call_guard(ctx, turn, cbs)
            turn = _maybe_failover_worker_account(
                ctx, cfg, task, args, gw, turn,
                tunnel_ok=tunnel_ok, chrome_path=chrome_path, model_cands=model_cands,
                cbs=cbs, emit_notice=_emit_notice, stderr_fn=_stderr_progress,
            )
            if exec_mode == "image_gen":
                turn.setdefault("engine_used", "gemini_web")
                if fallback_reason:
                    turn["fallback_reason"] = fallback_reason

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
            human_cd = max(0, int(getattr(ctx, "human_captcha_cooldown_sec", 300) or 0))
            if human_cd > 0:
                try:
                    gw.set_cooldown(f"account:{ctx.acc_id}", human_cd, str(turn.get("error_code") or "needs_human"))
                except Exception:
                    pass
            gw.report_done({
                "task_id": task_id,
                "status": "needs_human",
                "error_code": str(turn.get("error_code") or "needs_human"),
                "error": turn.get("error", ""),
                "exit_code": 4,
            })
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
            fail_rc = int(turn.get("exit_code") or 1)
            patch_saved = ""
            if ctx.wt_info is not None:
                try:
                    patch_saved = _cli().worktree_iso.abort_and_preserve_patch(ctx.wt_info, task_id, _cli().RUNTIME_DIR / "reports")
                except Exception as wt_exc:
                    _cli()._stderr_warn("abort_preserve_patch", wt_exc)
                if patch_saved:
                    gw.update_task({"task_id": task_id, "patch_path": patch_saved})
            gw.report_done({
                "task_id": task_id,
                "status": "failed",
                "error": str(turn.get("error", "委派执行失败")),
                "error_code": str(turn.get("error_code") or ""),
                **_cli().task_bus.extract_media_meta(turn, include_baseline=True),
                "exit_code": fail_rc,
            })
            return fail_rc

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
        err_payload: dict[str, Any] = {
            "task_id": task_id,
            "status": "failed",
            "error": str(exc),
            "exit_code": 1,
        }
        if ctx.last_engine_used:
            err_payload["engine_used"] = ctx.last_engine_used
        if ctx.last_submit_state:
            err_payload["submit_state"] = ctx.last_submit_state
        if ctx.last_charged:
            err_payload["charged"] = ctx.last_charged
        gw.report_done(err_payload)
        return 1
    finally:
        rel_tab_fn = getattr(gw, "release_tab_lease", None)
        if callable(rel_tab_fn):
            try:
                rel_tab_fn(task_id)
            except Exception:
                pass
        rel_slot_fn = getattr(gw, "release_slot", None)
        if callable(rel_slot_fn):
            try:
                rel_slot_fn(task_id)
            except Exception:
                pass
        if ctx.port and int(ctx.port) > 0:
            try:
                import cdp_protocol
                cdp_protocol.prune_unused_tabs(ctx.port, max_tabs=cdp_protocol.DEFAULT_MAX_TABS_PER_PORT)
            except Exception:
                pass
