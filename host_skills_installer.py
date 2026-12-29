"""WinControl_MCP Host-Agent Unified Skill & Rule Installer (split from delegate_cli.py).

Manages native SKILL.md / Rule installation, scanning, verification, and cleanup across
Antigravity, Codex, Claude Code, TRAE (CN & Intl), WorkBuddy, and Cursor.
Shared/monkeypatchable symbols are resolved dynamically via `_cli()`.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import fs_atomic
from runtime_common import APP_VERSION

SKILL_NAME = "wincontrol"
RESUME_SKILL_NAME = "wincontrol-resume"
SKILL_VERSION = "0.6.3"
BETA_LOOP_SKILL_NAME = "wincontrol-loop"
BETA_LOOP_SKILL_VERSION = "0.5.4"
SKILL_MANAGED_BY = "wincontrol-mcp"


def _cli() -> Any:
    mod = sys.modules.get("delegate_cli")
    if mod is not None:
        return mod
    import delegate_cli
    return delegate_cli


# ---------------------------------------------------------------------------
# Host-Agent Unified Skill & Rule Installer (v0.3.2 SSOT + Real-Machine Verification)
# ---------------------------------------------------------------------------
def _codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def _trae_home() -> Path:
    """Resolve TRAE user data directory (prefers TRAE_HOME, then domestic ~/.trae-cn, then ~/.trae)."""
    env_home = os.environ.get("TRAE_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    home = Path.home()
    cn_dir = home / ".trae-cn"
    intl_dir = home / ".trae"
    if cn_dir.is_dir():
        return cn_dir
    if intl_dir.is_dir():
        return intl_dir
    return cn_dir


def trae_data_folder_name() -> str:
    """Return display folder name for resolved TRAE home (e.g. '.trae-cn' or '.trae')."""
    name = _trae_home().name
    return name if name else ".trae-cn"


def _workbuddy_home() -> Path:
    """Resolve WorkBuddy user data directory (prefers WORKBUDDY_HOME, default ~/.workbuddy)."""
    env_home = os.environ.get("WORKBUDDY_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".workbuddy"


def _write_text_atomic_lf(path: Path, content: str) -> None:
    """Atomically write UTF-8 text with LF newlines (required for cross-client SKILL.md compliance)."""
    fs_atomic.atomic_write_text(path, content, newline="\n", retries=3)


def trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${SKILL_NAME}"
    return f"/{SKILL_NAME}"


def resume_trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${RESUME_SKILL_NAME}"
    return f"/{RESUME_SKILL_NAME}"


def loop_trigger_syntax_for_agent(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag == "codex":
        return f"${BETA_LOOP_SKILL_NAME}"
    return f"/{BETA_LOOP_SKILL_NAME}"


_HOST_INSTALL_CACHE_TTL_SEC = 60.0
_HOST_INSTALL_CACHE_LOCK = threading.Lock()
_HOST_INSTALL_CACHE: dict[str, tuple[float, bool]] = {}

_HOST_VERIFY_CACHE_LOCK = threading.Lock()
_HOST_VERIFY_CACHE: tuple[tuple[int, int], dict[str, dict[str, Any]]] | None = None


def invalidate_host_install_cache() -> None:
    """Clear cached host-agent installation detection results."""
    with _HOST_INSTALL_CACHE_LOCK:
        _HOST_INSTALL_CACHE.clear()


def _detect_host_installed_uncached(agent: str) -> bool:
    ag = (agent or "").strip().lower()
    home = Path.home()
    if ag == "antigravity":
        return (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
    if ag == "codex":
        return _codex_home().is_dir() or shutil.which("codex") is not None
    if ag == "claude":
        return (home / ".claude").is_dir() or shutil.which("claude") is not None
    if ag == "cursor":
        return (home / ".cursor").is_dir() or shutil.which("cursor") is not None
    if ag == "trae":
        local_app = Path(os.environ.get("LOCALAPPDATA", "") or (home / "AppData" / "Local"))
        return (
            _trae_home().is_dir()
            or (home / ".trae-cn").is_dir()
            or (home / ".trae").is_dir()
            or (local_app / "Programs" / "Trae CN").is_dir()
            or (local_app / "Programs" / "Trae").is_dir()
            or shutil.which("trae-cn") is not None
            or shutil.which("trae") is not None
        )
    if ag == "workbuddy":
        local_app = Path(os.environ.get("LOCALAPPDATA", "") or (home / "AppData" / "Local"))
        return (
            _workbuddy_home().is_dir()
            or (home / ".workbuddy").is_dir()
            or (local_app / "WorkBuddy").is_dir()
            or (local_app / "Programs" / "WorkBuddy").is_dir()
            or shutil.which("workbuddy") is not None
        )
    return False


def detect_host_installed(agent: str, *, use_cache: bool = True) -> bool:
    ag = (agent or "").strip().lower()
    now_m = time.monotonic()
    if use_cache:
        with _HOST_INSTALL_CACHE_LOCK:
            cached = _HOST_INSTALL_CACHE.get(ag)
            if cached is not None and (now_m - cached[0]) < _HOST_INSTALL_CACHE_TTL_SEC:
                return cached[1]
    result = _detect_host_installed_uncached(ag)
    with _HOST_INSTALL_CACHE_LOCK:
        _HOST_INSTALL_CACHE[ag] = (now_m, result)
    return result


def load_host_verifications() -> dict[str, dict[str, Any]]:
    global _HOST_VERIFY_CACHE
    with _HOST_VERIFY_CACHE_LOCK:
        if not _cli().HOST_VERIFY_PATH.is_file():
            _HOST_VERIFY_CACHE = None
            return {}
        try:
            st = _cli().HOST_VERIFY_PATH.stat()
            sig = (int(st.st_mtime_ns), int(st.st_size))
            if _HOST_VERIFY_CACHE is not None and _HOST_VERIFY_CACHE[0] == sig:
                return copy.deepcopy(_HOST_VERIFY_CACHE[1])
            raw = json.loads(_cli().HOST_VERIFY_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                parsed = {str(k).lower(): v for k, v in raw.items() if isinstance(v, dict)}
                _HOST_VERIFY_CACHE = (sig, copy.deepcopy(parsed))
                return parsed
        except Exception as exc:
            _cli()._stderr_warn("load_host_verifications", exc)
        return {}


def record_host_verification(
    agent: str,
    *,
    source: str = "ping",
    gateway_online: bool = True,
    delegate_enabled: bool = True,
    ready_accounts: int | None = None,
    task_id: str = "",
) -> dict[str, Any]:
    ag = (agent or "cli").strip().lower()
    entry: dict[str, Any] = {
        "agent": ag,
        "last_verified_at": time.time(),
        "source": source,
        "gateway_online": bool(gateway_online),
        "delegate_enabled": bool(delegate_enabled),
        "cli_version": APP_VERSION,
        "skill_version": SKILL_VERSION,
    }
    if ready_accounts is not None:
        entry["ready_accounts"] = int(ready_accounts)
    if task_id:
        entry["last_task_id"] = task_id
    try:
        data = load_host_verifications()
        data[ag] = entry
        _write_text_atomic_lf(_cli().HOST_VERIFY_PATH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        _cli()._stderr_warn("record_host_verification", exc)
    return entry


def cmd_ping(args: argparse.Namespace) -> int:
    cfg = _cli().load_config()
    gw = _cli().GatewayClient(cfg)
    gw_ok, gw_info = gw.health()
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    delegate_enabled = bool(dcfg.get("enabled", True))
    ready_accounts = 0
    initialized_accounts = 0
    accounts_summary: list[dict[str, Any]] = []
    for acc in _cli().get_accounts(cfg):
        port = int(acc.get("cdp_port", 9222) or 9222)
        cdp_ok, _ = _cli().cdp_driver.is_cdp_reachable(port)
        try:
            prof_init = bool(_cli().cdp_driver.is_account_profile_initialized(acc))
        except Exception:
            prof_init = False
        if cdp_ok:
            ready_accounts += 1
        if prof_init:
            initialized_accounts += 1
        accounts_summary.append({
            "id": str(acc.get("id", "")),
            "label": str(acc.get("label", "")),
            "cdp_port": port,
            "cdp_reachable": bool(cdp_ok),
            "profile_initialized": prof_init,
            "auto_launch_supported": True,
        })
    configured_accounts = len(accounts_summary)
    auto_launch_ready = bool(initialized_accounts > 0 or ready_accounts > 0)

    host_agent = (getattr(args, "host_agent", "") or "cli").strip().lower()
    verify_rec = None
    if gw_ok:
        verify_rec = record_host_verification(
            host_agent,
            source="ping",
            gateway_online=True,
            delegate_enabled=delegate_enabled,
            ready_accounts=ready_accounts,
        )

    try:
        import media_store as _ms_ping  # type: ignore

        cf_info = _ms_ping.detect_craft_flow_plugin()
    except Exception:
        cf_info = {"installed": False, "path": "", "version": ""}

    res = {
        "ok": bool(gw_ok),
        "version": APP_VERSION,
        "skill_version": SKILL_VERSION,
        "host_agent": host_agent,
        "gateway_online": bool(gw_ok),
        "gateway_url": gw.base_url,
        "delegate_enabled": delegate_enabled,
        "ready_accounts": ready_accounts,
        "configured_accounts": configured_accounts,
        "initialized_accounts": initialized_accounts,
        "auto_launch_supported": auto_launch_ready,
        "accounts": accounts_summary,
        "capabilities": {
            "image_gen": True,
            "image_command": "wincontrol image",
            "auto_storyboard_manifest": True,
            "manifest_filename": "storyboard_manifest.json",
            "craft_flow_installed": bool(cf_info.get("installed")),
            "craft_flow_version": str(cf_info.get("version") or ""),
            "craft_flow_mode": "local_only_zero_cost",
            "craft_flow_local_tools": [
                "open_studio",
                "add_layer(autoCutout=false)",
                "update_layers",
                "inspect_svg",
                "edit_svg",
                "build_scene_timeline",
                "caption_video(action=\"burn\")",
                "export_project",
            ],
            "beta_loop_enabled": bool(dcfg.get("beta_loop_enabled", False)),
            "beta_loop_max_rounds": max(1, min(int(dcfg.get("beta_loop_max_rounds", 3) or 3), 20)),
            "beta_loop_max_rounds_limit": 20,
            "beta_loop_max_evidence_rounds_limit": 10,
            "beta_loop_role_mode": (
                str(dcfg.get("beta_loop_role_mode") or "web_readonly").strip().lower()
                if str(dcfg.get("beta_loop_role_mode") or "").strip().lower() in ("web_readonly", "web_lead")
                else "web_readonly"
            ),
            "beta_loop_command": "wincontrol loop",
        },
        "verified_at": verify_rec["last_verified_at"] if verify_rec else 0.0,
        "note": (
            (
                "WinControl 网关连通正常，托管浏览器当前未启动（休眠中），但已配置已登录账号，"
                "发起 delegate / loop start --step 时将自动通过网关拉起，无需手动打开控制台。"
                if (ready_accounts == 0 and initialized_accounts > 0)
                else "WinControl 网关连通正常，已在控制台点亮该客户端的「已验证」状态。"
            )
            if gw_ok and delegate_enabled
            else ("WinControl 网关在线，但「省额委派模式」总开关当前为关闭状态。" if gw_ok else "WinControl 本地网关未运行，请先启动 WinControl 服务。")
        ),
    }
    _cli()._print_result(res, args.format)
    return 0 if gw_ok else 1


def _render_codex_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl 省额委派与生图"\n'
        '  short_description: "通过 WinControl 网关委派 Gemini 任务、生图分镜与 Craft Flow 清单（禁 CUA）"\n'
        f'  default_prompt: "使用 ${SKILL_NAME} 检查本机 WinControl 网关连通性与生图/Craft Flow 协同能力并汇报状态。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_codex_resume_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl 原会话续聊 / 拾取"\n'
        '  short_description: "复用历史 Gemini Web 会话继续追问，或零额度拾取上次结果"\n'
        f'  default_prompt: "使用 ${RESUME_SKILL_NAME} 零额度拾取最近一次 WinControl 委派结果。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_codex_beta_loop_openai_yaml() -> str:
    return (
        "interface:\n"
        '  display_name: "WinControl [Beta] 双脑闭环"\n'
        '  short_description: "本地唯一写者 + Gemini Web 只读参谋多轮闭环（达标提前退出/熔断）"\n'
        f'  default_prompt: "使用 ${BETA_LOOP_SKILL_NAME} 检查 Beta 闭环开关状态并汇报当前可续跑进度。"\n'
        "policy:\n"
        "  allow_implicit_invocation: true\n"
    )


def _render_beta_loop_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    ltrig = loop_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl [Beta] 双脑闭环协作"\n'
        'display_name_en: "WinControl Beta Dual-Brain Loop"\n'
        'description_zh: "本地 Agent 与 Gemini Web（只读参谋）围绕同一目标多轮闭环协作，支持断点续跑、提前收敛与防打转熔断。"\n'
        'description_en: "Host-driven multi-round closed-loop collaboration with Gemini Web (read-only advisor), with persistence, early exit, and stagnation breakers."\n'
        if ag == "workbuddy"
        else ""
    )
    trae_cmd_tip = (
        "\n- **TRAE 终端提示**：cmd/bash 终端去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，不要拼接 `;` / `&&`。\n"
        if ag == "trae"
        else ""
    )
    return (
        "---\n"
        f"name: {BETA_LOOP_SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"  {ltrig} / [Beta] WinControl 双脑闭环协作：当用户输入 {ltrig}、要求“开个双脑闭环 / 和 Gemini 网页端多轮闭环开发或审查 / 跑通测试就停 / 续跑上次闭环”时激活。\n"
        "  默认 Web 只读参谋 + 本地唯一写者，支持最大轮数硬控、达标提前收敛与可存续断点续跑。\n"
        "metadata:\n"
        f'  version: "{BETA_LOOP_SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        '  channel: "beta"\n'
        "---\n"
        f"# WinControl v{BETA_LOOP_SKILL_VERSION} [Beta] 双脑闭环协作技能 ({ag})\n\n"
        "## 1. 先检查总开关与默认分工（免重启秒停）\n"
        "执行只读自检，确认 `capabilities.beta_loop_enabled` 为 `true`，并读取当前控制台默认分工 `capabilities.beta_loop_role_mode`：\n"
        "```powershell\n"
        f'& "{cli_str}" ping --host-agent {ag} --format json\n'
        "```\n"
        "- 若返回 `beta_loop_enabled: false` 或 HTTP `403 beta_loop_disabled`，**立刻停止**并提示用户在 WinControl 控制台「系统设置 → 自动多轮配合」开启开关，严禁重试或绕过。\n"
        "- **浏览器休眠不是阻塞**：若 `ready_accounts: 0`（`cdp_reachable: false`）但 `auto_launch_supported: true` 或账号 `profile_initialized: true`，仅表示托管浏览器当前未启动；`loop start --step` 会经由网关自动拉起 Chrome，**不要**停下来要求用户先去控制台手动打开浏览器。\n"
        "- **单入口双模式（默认沿用控制台选项，临时可口头切换）**：\n"
        "  - `web_readonly`（**稳妥审查**）：网页端只读出主意、本地 AI 改代码；适合高风险安全审计、架构对抗审查、疑难排障。\n"
        "  - `web_lead`（**省额主力**）：网页端在隔离 `git worktree` 副本中主导读/改/自测，网关锁定测试文件防作弊并本地独立重跑 `--verify` 导出 `.patch`；**必须提供 `--verify`**。适合多文件开发/重构/常规 Bug 修复（**严禁本地先通读源码造成双倍 Token！**）。\n"
        "  - 若默认选了 `web_lead` 但本次任务无验收命令（如纯排查/审查），**自动传 `--role-mode web_readonly`** 退回稳妥审查，勿报错卡住。\n\n"
        "## 2. 发起 / 续跑 / 中止（轮数上限：开发 `1–20` 轮、补证据 `0–10` 轮）\n"
        "1. **省轮一键发起（推荐）**：`--cwd` 请指向实际工程目录；`--step` 合并建档与第 1 轮下发；`--auto-verify` 由 CLI 独立跑测（0 LLM Token）：\n"
        "```powershell\n"
        "# 省额主力（web_lead，务必不要先自己读 src/ 或 tests/）：\n"
        f'& "{cli_str}" loop start --host-agent {ag} --role-mode web_lead --cwd "<真实工程目录>" --goal-file "<goal.md>" --verify "<无转义引号的测试命令>" --auto-accept-on-pass --max-rounds 3 --step --auto-verify --format json\n'
        "# 稳妥审查（web_readonly，省略 --role-mode 则自动沿用控制台默认）：\n"
        f'& "{cli_str}" loop start --host-agent {ag} --cwd "<真实工程目录>" --goal-file "<goal.md>" --max-rounds 3 --step --format json\n'
        "```\n"
        "2. **继续下一轮**（强制锁定原会话；`web_lead` 自动复用同一隔离 worktree；大段日志或跨白名单证据用 `--evidence-file`，**会自动计入补证据轮上限**）：\n"
        "```powershell\n"
        f'& "{cli_str}" loop step <loop_id|last> --summary "<本轮思考或改动摘要>" --auto-verify --format json\n'
        "# 回传大段命令输出或跨白名单证据时（勿写“请定案”，要求逐项核对缺口与反证）：\n"
        f'& "{cli_str}" loop step <loop_id|last> --summary "已回传本轮证据/复测结果，请逐项核对上一轮缺口、未证伪假说与副作用；仍有未闭合项请继续 need_evidence 或 continue" --evidence-file "<evidence.md>" --format json\n'
        "```\n"
        "3. **本地执行后记录客观结果**（`--run-verify` 自动运行 `--verify` 并填退出码、`diff --stat`、越界检查与 `.patch`）：\n"
        "```powershell\n"
        "# 若 Web 返回 need_evidence（不耗开发轮；满额时会保留最后 1 次收口定案轮）：\n"
        f'& "{cli_str}" loop record <loop_id|last> --kind evidence --summary "<补齐的证据摘要>" --format json\n'
        "# 若完成本地修改后自动验收记录：\n"
        f'& "{cli_str}" loop record <loop_id|last> --kind round --run-verify --summary "<本地改动摘要>" --format json\n'
        "```\n"
        "4. **可存续续跑（`/compact` / 新窗口 / 超时 / 人工验证后）**：\n"
        "```powershell\n"
        f'& "{cli_str}" loop status last --format json\n'
        "# 若上次超时且网页已答完：\n"
        f'& "{cli_str}" harvest <last_task_id> --format json\n'
        f'& "{cli_str}" loop sync last --format json\n'
        "# 若上次因人工验证/限流停在 halted_needs_human：\n"
        f'& "{cli_str}" loop resume last --format json\n'
        "```\n"
        "5. **随时中止**：\n"
        "```powershell\n"
        f'& "{cli_str}" loop stop last --reason "user_requested" --format json\n'
        "```\n\n"
        "## 3. 适用边界与铁律\n"
        "- **何时不开闭环**：几十行内单文件明确小改直接本地做更快更省。\n"
        "- **防降质防作弊**：`web_lead` 必须凭本地独立 `verify_exit_code == 0` 且无 `scope_violation` 才算收敛，交付前汇报 `patch_path` 与 `last_diff_stat` 供确认合入。\n"
        "- **严禁硬撑超轮**：只要状态机返回 `converged` / `halted_stagnant` / `halted_max_rounds` / `halted_session_lost` / `halted_needs_human` / `stopped`，立刻停止并汇报每轮证据链与结论。\n"
        "- **零污染既有入口**：普通 `/wincontrol` 保持单次委派，不默认触发闭环。\n"
        "- **自动收口与防绕过**：`web_readonly` 且无 `--verify` 时，只要 Web 明确输出 `converged`（无 P0 且 JSON 合法），状态机会自动收口为 `converged (consensus_only)`；配置了 `--verify` 或处于 `web_lead` 模式时，若未显式开启 `--auto-accept-on-pass`，即使本地测试通过，只要 Web 上一轮不是 `converged`（或仍有 `has_p0`）就**必须交回 Web 二次复核**才算收敛。\n"
        "- **反草率收口与批判复核**：不要在补证据时催 Web“请定案”。收到 Web 结论（哪怕是 `converged`）前，本地应先核对：①上一轮清单是否全采齐；②有没有把推测写成已确认；③有无可低风险实测/复测的动作尚未验证。如有任何缺口，带着反证或复测数据继续发起下一轮。"
        f"{trae_cmd_tip}"
    )


def _render_unified_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    trig = trigger_syntax_for_agent(ag)
    rtrig = resume_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl 省额委派"\n'
        'display_name_en: "WinControl Delegate"\n'
        'description_zh: "通过本机 WinControl_MCP 网关委派重度任务或零积分生图/出分镜，自动维护 Craft Flow 分镜清单 storyboard_manifest.json（等待期间 0 宿主 Token）。"\n'
        'description_en: "Delegate heavy tasks or generate lossless images/storyboards with auto storyboard_manifest.json for Craft Flow via local WinControl_MCP gateway."\n'
        if ag == "workbuddy"
        else ""
    )
    if ag == "codex":
        host_note = (
            "\n- **严禁误触 Codex Computer Use（重要红线）**：本技能是通过本机命令行网关 `wincontrol.bat` 驱动 Gemini Web，**绝对禁止**调用 Codex 内置的 `computer-use` / `@oai/sky` 去截图、查看、点击 WinControl 控制台窗口或操作浏览器下载图片！无论用户输入 `$wincontrol` 还是 `/wincontrol`（含出图需求），都必须且仅允许直接执行下方的 `wincontrol.bat` 命令。\n"
            "- **Codex 出图与沙箱落盘规范**：在 Codex 中执行出图时，**必须**通过 `--output-dir \"<当前工程内相对路径>\"`（如 `assets/storyboard`）让图片直落盘到当前工作区内，这样你无需跨沙箱审批即可直接 `view_image` 或引用；长出图提示词请先写入 UTF-8 文件再传 `--task-file`。\n"
            "- **Codex 生效范围**：Codex 仅在**新聊天（新线程）**中扫描加载新安装的技能（旧会话无法识别刚开启的技能，请开新聊天输入 `$wincontrol 自检` 验证）。\n"
        )
    elif ag == "trae":
        host_note = (
            "\n- **TRAE 合规与审批提示**：本技能同时适用于 TRAE Agent 窗口与 IDE 窗口（可在对话中直接输入 `/wincontrol` 或口头说明“用 wincontrol 技能”触发；续聊或零额度拾取请使用 `/wincontrol-resume`）。若 TRAE 处于「手动审批」模式，首次运行 `wincontrol.bat` 时按弹窗放行即可，严禁绕过审批或直接访问 TRAE/WinControl 内部文件。\n"
            "- **TRAE 沙箱、出图直落盘与隔离分支协作规范**：出图任务请务必传 `--output-dir \"<当前工程内相对路径>\"` 让图片直落盘至工程目录，直接消费 stdout JSON 中的 `images[]`，且**出图严禁传 `--isolate`**。代码改造使用 `--isolate` 时，工作树位于 `%LOCALAPPDATA%\\WinControl_MCP\\worktrees`，完成后直接在原工程执行 `git cherry-pick <commit_sha>` 或 `git apply <patch_path>`。\n"
            "- **TRAE 终端命令写法**：PowerShell 终端使用 `& \"<cli_path>\" ...`；若当前终端为 cmd 或 Git Bash，去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，且**不要**与 `;` / `&&` / 重定向链拼接，避免触发高危命令审批。\n"
        )
    elif ag == "workbuddy":
        host_note = (
            "\n- **WorkBuddy 工作区与出图防呆铁律**：WorkBuddy 默认会话目录（`~/WorkBuddy/<timestamp>/`）**不是 Git 仓库**。代码改造委派时 `--cwd` **必须**传实际工程目录，严禁把默认会话目录传给 `--isolate`；灵感单图/出图任务可直落盘至工程 `--output-dir` 或 `~/WorkBuddy/<timestamp>/outputs/`，且**严禁传 `--isolate`**。\n"
            "- **WorkBuddy 合规边界**：仅通过本技能调用 `wincontrol.bat`，绝不触碰 `~/.workbuddy/` 下的 `buddy-skill-store`、sqlite、凭据或迁移标记文件。\n"
        )
    elif ag == "antigravity":
        host_note = (
            "\n- **Antigravity 出图与 TTFT 保护规范**：当用户明确要求用 `/wincontrol` 出图时，优先走 `wincontrol image` 直落盘至当前工程 `--output-dir`（默认自动维护 `storyboard_manifest.json`）；批量分镜出图后优先消费 stdout JSON 的 `images[]`（路径、分辨率、`aspect_match`）与 `manifest_path` 并输出可点击 `file://` 链接，**切勿**在 >150k token 主会话中把全量分镜图逐张 `read_file` 塞入上下文（批量视觉抽检请委派只读子代理）。\n"
            "- **Craft Flow 纯本地后期协同（零积分 / 零付费 API / 零未签名 UIA）**：若本机已安装 `craft-flow` 插件（`craft-flow_studio` MCP），在用户要求做分镜画布排版、SVG 改字或时间线粗剪 MP4 时，直接读取 `storyboard_manifest.json`，**仅允许调用纯本地零费工具**：`open_studio`、`add_layer(autoCutout=false)`、`update_layers`、`inspect_svg`、`edit_svg`、`build_scene_timeline`、`caption_video(action=\"burn\")`、`export_project`。\n"
            "  - **3 条协同硬红线**：① **严禁静默调用付费 API 工具**（`add_layer(autoCutout=true)` / `extract_layers` / `generate_layered_svg` / `polish_project` / `generate_audio` / `generate_video` / `caption_video(action=\"transcribe\")`），除非用户明确确认付费；② **严禁调用 `studio_*` 内部专用工具或绕过 Flow 查价确认**；③ 出图超时或中断后**严禁重复出图补下载**，先执行 `& \"" + cli_str + "\" harvest --list-pending --format json` 零额度拾取 7 天内待取回作品。\n"
        )
    elif ag == "claude":
        host_note = (
            "\n- **Claude Code 出图直落盘规范**：出图任务务必通过 `--output-dir \"<项目内相对路径>\"` 直落盘到项目目录（避免跨目录读取 `.runtime/` 触发权限确认）；批量分镜先核验 JSON 尺寸与 `aspect_match`，仅对关键帧或异常帧按需 `Read`。\n"
        )
    else:
        host_note = ""

    desc_extra = "、/wincontrol（CLI 网关，严禁使用 Computer Use 抓窗口）" if ag == "codex" else ""
    if ag == "antigravity":
        skill_desc = (
            f"  {trig} / WinControl 省额委派与生图/Craft Flow 协同：当用户提到 {trig}、WinControl、winmcp、winworkmcp、省额委派、委派给 Gemini、交给 Gemini 做，\n"
            "  或需要连续参考图分镜、原会话局部改图、2K+ 无损原图直落盘、省 Antigravity 额度批量出图、以及为 Craft Flow 纯本地画布/SVG/时间线准备带 storyboard_manifest.json 的分镜素材时立即激活。\n"
        )
        image_routing_matrix = (
            "## 1.5 🎨 生图与 Craft Flow 纯本地协同决策矩阵（何时调用 / 何时不调用）\n"
            "- **核心原则**：生图统一走 `wincontrol image`（双引擎合规通道：默认 `flow_first` 优先走 Google Flow Nano Banana 3 零积分出图，Flow 不可用时自动透明回退 Gemini Web；`resume` 续聊改图自动锁定 Gemini Web；自动写入 `<output_dir>/storyboard_manifest.json`），Craft Flow 仅用于**纯本地零费后期**（画布排版 / SVG 改字 / 时间线粗剪 MP4），**绝不**触发 Craft Flow 的未签名 `flow-ui.exe` RPA 或静默调用付费 API。\n"
            "| 用户诉求 | 首选方式 | 关键动作 |\n"
            "| :--- | :--- | :--- |\n"
            "| 显式 `/wincontrol` 出图、多镜连续分镜（需 `--attach` 保持人设/画风一致）、原会话局部改图（`resume`）、批量出图省额度、2K+ 无损原图直落盘、或为 Craft Flow 准备分镜素材 | **`wincontrol image`** | 传 `--output-dir` + `--filename` + `--aspect`（可用 `--count 1..4`、`--resolution 1k|2k`、`--engine auto|flow|gemini`）；若后续要在 Craft Flow 加字/排版，追加 `--no-text` 出纯底图 |\n"
            "| 已有本地图片或 `storyboard_manifest.json`，需要分层画布排版、SVG 改字、时间线粗剪 MP4、烧录字幕 | **Craft Flow 纯本地零费工具**（需本机已装 `craft-flow` 插件） | 读取 `storyboard_manifest.json`，仅调用 `open_studio`、`add_layer(autoCutout=false)`、`update_layers`、`inspect_svg`、`edit_svg`、`build_scene_timeline`、`caption_video(action=\"burn\")`、`export_project` |\n"
            "| 仅需 1 张快速独立配图/UI 占位图，不涉及分镜/参考图接力/Craft Flow，且用户未要求走 WinControl | **Antigravity 原生 `image-generator`** | 零外部依赖、单步最快 |\n"
            "| 架构图 / 流程图 / 时序图 / 数据图表 / 纯代码矢量图标 | **直接写 Mermaid / SVG / 代码** | 无需调用生图模型 |\n\n"
        )
    else:
        skill_desc = (
            f"  {trig} / WinControl 省额委派与合规生图：当用户提到 {trig}{desc_extra}、WinControl、winmcp、winworkmcp、省额委派、委派给 Gemini、交给 Gemini 做，\n"
            f"  或要求画图、生图、生成图片、做海报、画封面、出分镜、配图、参考图改图、制作 Craft Flow 分镜素材时（即使未显式输入 {trig}）立即激活。\n"
            "  通过本机 WinControl_MCP CLI 网关执行重度委派，或走双引擎（默认 Google Flow 0 积分优先，不可用回退 Gemini Web）无损出图（自动维护 storyboard_manifest.json，等待期间 0 宿主 Token）。\n"
        )
        image_routing_matrix = (
            "## 1.5 🎨 生图与 Craft Flow 分镜协同决策矩阵（何时调用 / 何时不调用）\n"
            "- **✅ 应当主动调用 `wincontrol image`（无需等用户敲 `{trig}`）**：\n"
            "  - 当前宿主无原生高质量生图能力。只要用户要求**画图、生图、生成海报/封面/插画/产品配图、多镜分镜、参考图一致性出图、原会话局部改图、或为 Craft Flow 生成分镜素材**，**直接调用下方 `wincontrol image`**（默认 `flow_first` 双引擎：优先 Google Flow Nano Banana 3 零积分出图，不可用时自动回退 Gemini Web；严禁回复“无法生成图片”、严禁画简陋 ASCII 敷衍、严禁调用桌面截图/Computer Use 点击浏览器）。\n"
            "  - **与 Craft Flow 零风险接力**：`wincontrol image` 默认在 `--output-dir` 下自动原子维护 `storyboard_manifest.json`。若图片后续要放进 Craft Flow 画布加文字/改字或做时间线粗剪，主动追加 `--no-text` 生成无字纯底图，并用统一 `--output-dir` + 递增 `--filename`（如 `shot_01`、`shot_02`）+ `--attach <上镜或人设图>` 保持画风一致；完成后告知用户 `manifest_path`，提示可在 Antigravity 侧边栏打开 Craft Flow 纯本地画布/SVG/时间线直接导入排版与粗剪（绝不触发 Craft Flow 未签名 `flow-ui.exe` 或付费 API）。\n"
            "  - **零额度防重复兜底**：若出图超时或中断，**严禁重复出图**，先执行 `& \"" + cli_str + "\" harvest --list-pending --format json` 零额度取回 7 天内已生成的作品。\n"
            "- **⛔ 不应调用 `wincontrol image`**：\n"
            "  - 架构图/流程图/数据图表/简单 UI 矢量图标（直接写 Mermaid / SVG / 代码）。\n"
            "  - 网关返回 `403` / `delegate_disabled`（用户关了省额委派总开关）或无就绪账号时，直接如实提示用户开启，严禁绕过网关。\n\n"
        ).replace("{trig}", trig)
    return (
        "---\n"
        f"name: {SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"{skill_desc}"
        "metadata:\n"
        f'  version: "{SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        "---\n"
        f"# WinControl v{SKILL_VERSION} 统一省额委派与生图协同技能 ({ag})\n\n"
        "## 1. 触发原则（明确点名必委派 + 生图主动路由 + 重任务按需）\n"
        f"- **显式点名无条件走网关**：只要用户输入 `{trig}`，或口语提到 `WinControl` / `winmcp` / `winworkmcp` / `省额委派` / `交给 Gemini`，**无论任务大小一律走下方网关命令委派**，严禁以“任务简单”为由擅自本地处理。\n"
        "- **重度任务按需委派**：面对跨多文件代码审查、深度架构评估、长文档/PDF/截图分析、大规模重构（配合 `--isolate`）时可主动调用；日常 1~2 步简单本地修改保留在原生执行。\n"
        "- **免重启秒停纪律**：若执行命令返回 HTTP `403` 或 `delegate_disabled`（用户在控制台关闭了「省额委派模式」总开关），**立即停止委派并回归本地原生处理，严禁重试或要求重启客户端**。\n\n"
        f"{image_routing_matrix}"
        "## 2. 反绕过红线（严禁违规直连）\n"
        "- **绝对禁止**直接 `import server`、调用 `WinControl_MCP` 源码内部函数、直接读取 `config.json` 中的凭据，或自己写本地脚本冒充 WinControl 网关执行。\n"
        f"- 如需查看当前允许目录或策略配置，请使用只读脱敏命令：`& \"{cli_str}\" config list --format json` 或 `& \"{cli_str}\" config get allowed_roots --format json`。\n"
        f"- 所有委派与自检**必须且仅允许**通过下方官方 CLI 入口 `& \"{cli_str}\"` 完成。\n\n"
        "## 3. 自检连通性（用户要求自检 / ping / 测试连通时）\n"
        "执行以下只读命令，并原样向用户汇报 `gateway_online`、`delegate_enabled` 与 `ready_accounts`：\n"
        "```powershell\n"
        f'& "{cli_str}" ping --host-agent {ag} --format json\n'
        "```\n\n"
        "## 4. 标准委派调用范式（0-Token-Wait，严禁循环轮询）\n"
        "1. 将较长任务说明写入 UTF-8 临时文件（如 `task.md`），避免 Windows PowerShell 引号转义问题。\n"
        "2. 执行单次命令（等待期间由宿主后台自动唤醒，0 Token 消耗；建议将后台通知超时 `NotificationTimeoutSeconds` 设为 **`300`（Chat）~ `480`（Task）**，运行期间进度心跳会自动输出到 `stderr` 任务日志 `[wincontrol] ...`，期间切勿反复轮询 `ping` / `--help` / `manage_task`）：\n"
        "```powershell\n"
        f'& "{cli_str}" delegate --host-agent {ag} --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json\n'
        "```\n"
        "3. **尊重控制台默认模式**：默认**不要**传 `--preset` / `--ui-mode` / `--thinking-level`，直接服从 WinControl 控制台当前配置的策略档位（默认智能平衡：常规走 `Chat · 4 Neon High`，附件/隔离改码走 `Task · 4 Neon`）；仅当用户口头点名“用 Task 模式”或“用 High/Medium/Low”时再按需追加对应覆写参数。\n"
        "4. **隔离与只读审查分工**：代码改造型任务推荐加 `--isolate`（外部 `git worktree` 隔离）或 `--allow-write \"src/**\"`；**纯只读代码审查/未提交 diff 分析严禁加 `--isolate`**（因为 worktree 仅含 `HEAD` 提交且在受限沙箱下可能触发只读拦截），直接在原工程目录执行只读委派即可。\n"
        f"5. **原会话续聊与零额度拾取**：若需针对刚完成的任务继续追问，请使用 `{rtrig}` 或 `& \"{cli_str}\" resume <task_id|last> --task-file \"<followup.md>\" --format json`；若仅需零额度拾取结果，直接运行 `& \"{cli_str}\" resume <task_id|last> --format json`（或 `& \"{cli_str}\" harvest <task_id> --format json`），切勿盲目重跑。\n"
        "6. **双引擎出图模式（默认 Google Flow 0 积分 + 续聊改图自动走 Gemini Web）**：当用户要求用 WinControl 出图、画分镜或改图时，直接调用 `image` 子命令（默认跟随控制台 `image_engine`，通常为 `flow_first`：优先走 Google Flow Nano Banana 3，0 积分且不占 Gemini 5h 算力窗口，Flow 不可用时自动透明回退 Gemini 网页版；也可用 `--engine auto|flow|gemini` 覆写；`resume` 续聊改图自动锁定 Gemini 网页版）：\n"
        "   - **真实参数清单（切勿臆造 `--prompt`/`--aspect-ratio`/`--artifact-name`）**：`--task-file <utf8.md>`（长提示词首选，防 PowerShell 引号转义）、`--aspect <16:9|1:1|9:16|4:3>`、`--filename <stem>`、`--output-dir <dir>`、`--engine <auto|flow|gemini>`、`--count <1..4>`（默认 `1`，Flow 单次出图张数）、`--resolution <1k|2k>`（Flow 分辨率）、`--show-browser`（默认后台静默，仅排查登录/界面异常时显式弹出）、`--no-text`、`--no-manifest`、`--attach <ref.png>`（可重复传参保持系列风格一致）。\n"
        "   - **返回 JSON 解析字段**：消费 stdout JSON 时，务必直接读取 `images[0].path`（而非靠目录 glob 猜测），并核验 `width`、`height`、`download_source`（原图下载为 `flow_card_download_button`，页内回退为 `flow_page_fetch`）与 `degraded_thumbnail`（若为 `true` 表示仅取到低分辨率缩略图，应告警或重试）。\n"
        "   - **批量无人值守脚本注意事项**：① 必须严格校验子进程非零退出码（`rc != 0` 含参数错 `rc=2`、执行失败 `rc=1`、限流 `rc=15`、并发上限 `rc=16`，严禁静默吞错当成功）；② 跑批前先执行 `& \"" + cli_str + "\" config get image_engine --format json` 核对当前是 `flow_only` 还是 `flow_first`——若为 `flow_only`，Flow 瞬态失败不会自动回退 Gemini Web，需在控制台改为 `flow_first` 或在脚本内对 `rc=1` 且 `submit_state == \"NotSent\"` 的任务做退避重试。\n"
        "   - **全能多媒体模式（复合图文与批量出图标准路由 · 严禁手写 `for` 循环脚本）**：\n"
        "     - **单张独立图** → 直接调 `wincontrol image`；\n"
        "     - **2 张以上批量出图 / 多比例封面 / 系列配图** → **必须**写声明式 `jobs.json` 调用 `wincontrol image --batch-file \"<jobs.json>\" --format json`（内置单后台 Flow Tab 复用、`style_ref` 视觉统一、`min_px=1024` 缩略图门禁重试、`NotSent` 退避重试与 `--resume` 断点续跑）；\n"
        "     - **长文/排版（Canvas）+ 批量配图 + 可选调研（Deep Research）** → **必须**写 `manifest.json` 调用 `wincontrol studio --manifest \"<jobs.json>\" --format json`（Canvas/DR 与 Flow 队列安全并行，严守单账号 3 并发上限）；\n"
        "     - **铁律**：**严禁**宿主 AI 再手写临时 Python/PowerShell `for` 循环脚本反复冷启 `wincontrol image`！完成后只读消费 `studio_summary.json` 中的 `ok`、`failed_ids`、`degraded_ids` 与 `results[].path`（不把全量图片塞入主会话上下文）。\n"
        "```powershell\n"
        f'& "{cli_str}" image --host-agent {ag} --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_01" --aspect "16:9" --resolution "2k" --count 1 --task-file "<prompt.md>" --format json\n'
        f'# 2 张以上批量出图 / 多比例封面（单 Tab 复用 + 分辨率门禁 + 断点续跑）：\n'
        f'& "{cli_str}" image --batch-file "<jobs.json>" --cwd "<工作区路径>" --resume --format json\n'
        f'# 复合多媒体流水线（Canvas 长文 + Deep Research + 批量 Flow 配图）：\n'
        f'& "{cli_str}" studio --manifest "<manifest.json>" --cwd "<工作区路径>" --resume --format json\n'
        f'# 带人设/风格参考图出下一镜（可重复传 --attach）：\n'
        f'& "{cli_str}" image --host-agent {ag} --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_02" --aspect "16:9" --attach "<ref.png>" --task-file "<prompt2.md>" --format json\n'
        f'# 原会话局部改图（自动走 Gemini Web 并继承 output_dir）：\n'
        f'& "{cli_str}" resume <task_id|last> --host-agent {ag} --cwd "<工作区路径>" --filename "shot_01_v2" --task "把光线改为温暖黄昏" --format json\n'
        "```\n"
        "7. **双引擎生视频模式（0 积分 Gemini 优先 + Flow 积分硬护栏）**：当用户要求生成短视频或首尾帧动画时，调用 `video` 子命令：\n"
        "   - 默认遵循控制台 `video_engine`（默认 `gemini_web_first`，0 积分；若命中 5h 限流绝不静默切换扣分 Flow）。\n"
        "   - **严禁越权扣分红线**：调用 Google Flow 生视频前，**必须**先用 `--no-spend` 读取实时报价与余额并向用户汇报；**绝对禁止**在未经用户明确确认积分消耗前擅自传 `--confirm-credits`！若返回 `charged=\"maybe\"` / `Indeterminate`，**严禁自动重试**。\n"
        "```powershell\n"
        f'# 默认 0 积分 Gemini 网页版生视频：\n'
        f'& "{cli_str}" video --host-agent {ag} --cwd "<工作区路径>" --output-dir "outputs/videos" --filename "clip_01" --task "<prompt>" --format json\n'
        f'# Google Flow 只读报价演练（0 扣费）：\n'
        f'& "{cli_str}" video --engine flow --no-spend --model veo_3_1_lite --aspect 16:9 --cwd "<工作区路径>" --task "<prompt>" --format json\n'
        f'# 仅在用户明确确认积分后，才允许传 --confirm-credits <N> 执行扣分生成：\n'
        f'& "{cli_str}" video --engine flow --model veo_3_1_lite --max-credits 30 --confirm-credits 10 --image-start "<start.png>" --cwd "<工作区路径>" --task "<prompt>" --format json\n'
        "```\n"
        "8. **强制透明汇报与省 Token 读报告**：每次委派完成后向用户汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level`、`downgraded`（出图/视频任务汇报 `engine_used`、`fallback_reason`、`quoted_credits`、`images[]`/`videos[]` 的本地路径）；若 `\"downgraded\": true` 或存在 `mode_escalated_reason` / `ui_mode_fallback_reason`，必须如实说明。查看报告时遵循 `report_read_hint`（`short_report_read_full` 一次读完，避免重复切片）。\n"
        "9. **退出码规范**：`0`=成功（优先读 `summary` / `images[]` / `videos[]` 或按需读 `report_path`）；`2`=配置关闭或积分预算拦截（`credit_guard_blocked`）；`4`=`needs_human`（提示用户在 WinControl 控制台点击「一键置顶浏览器窗口」完成登录/授权）；`15`=`rate_limited`（尊重冷却或按 `next_steps` 切备用账号接力；若触发媒体熔断可运行 `guard-reset`）。"
        f"{host_note}"
    )


def _render_resume_skill(agent: str, cli_bat: Path) -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    rtrig = resume_trigger_syntax_for_agent(ag)
    wb_frontmatter = (
        'display_name: "WinControl 原会话续聊 / 拾取"\n'
        'display_name_en: "WinControl Resume & Harvest"\n'
        'description_zh: "复用历史 Gemini Web 会话继续追问，或不带追问时零额度拾取上次委派结果。"\n'
        'description_en: "Continue an existing Gemini Web conversation with follow-up prompts, or zero-quota harvest the latest reply."\n'
        if ag == "workbuddy"
        else ""
    )
    trae_cmd_tip = (
        "\n- **TRAE 终端提示**：cmd/bash 终端去掉前导 `& ` 直接执行 `\"<cli_path>\" ...`，不要拼接 `;` / `&&`。\n"
        if ag == "trae"
        else ""
    )
    return (
        "---\n"
        f"name: {RESUME_SKILL_NAME}\n"
        f"{wb_frontmatter}"
        "description: >-\n"
        f"  {rtrig} / WinControl 续聊与拾取：当用户输入 {rtrig}、要求“继续刚才的 Gemini 会话 / 接着追问 / 拾取上次委派结果 / harvest / resume”时激活。\n"
        "  在原 Gemini Web 会话中继续追问（锁定原账号与会话 ID，绝不静默新开对话），或不带追问内容时零额度拾取上次结果。\n"
        "metadata:\n"
        f'  version: "{SKILL_VERSION}"\n'
        f'  managed-by: "{SKILL_MANAGED_BY}"\n'
        f'  host-agent: "{ag}"\n'
        "---\n"
        f"# WinControl v{SKILL_VERSION} 原会话续聊与零额度拾取技能 ({ag})\n\n"
        "## 1. 适用场景\n"
        "- **原会话追问**：用户想在上一次（或指定 `task_id` 的）Gemini Web 会话基础上继续追问、补充要求或深入审查。\n"
        "- **零额度拾取（Harvest）**：上次任务超时或被中断，但 Gemini 网页端已经回答完毕，希望零额度直接把结果读回本地。\n\n"
        "## 2. 标准调用命令（严禁绕过网关）\n"
        "1. 若不确定 `task_id`，先查队列状态（也可直接传 `last` 自动匹配当前工作区最近一次有效会话）：\n"
        "```powershell\n"
        f'& "{cli_str}" status --format json\n'
        "```\n"
        "2. **原会话继续追问**（先将追问内容写入 UTF-8 文件 `followup.md`）：\n"
        "```powershell\n"
        f'& "{cli_str}" resume last --host-agent {ag} --cwd "<工作区路径>" --task-file "<followup.md>" --format json\n'
        "```\n"
        "3. **零额度拾取上次结果**（不传 `--task` / `--task-file` 即自动零额度拾取）：\n"
        "```powershell\n"
        f'& "{cli_str}" resume last --cwd "<工作区路径>" --format json\n'
        "```\n\n"
        "## 3. 安全护栏\n"
        "- **绝不静默新开对话**：若原会话 ID 校验不匹配或原会话仍在生成中，CLI 会明确报错中止，绝不消耗新会话额度静默重开。\n"
        "- **出图会话自动继承**：若源任务为 `image_gen` 出图任务，续聊改图或不带提示词的零额度拾取均自动继承 `image` 模式与原 `output_dir`，并把新图无损落盘返回 `images[]`。\n"
        f"- **严禁直读 `config.json`**：如需查看配置，请使用 `& \"{cli_str}\" config list --format json` 或 `config get <key>`。\n"
        "- 完成后同样必须向用户透明汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level` 与 `downgraded`。"
        f"{trae_cmd_tip}"
    )


def _render_rule(agent: str, cli_bat: Path, scope: str = "project") -> str:
    ag = (agent or "antigravity").strip().lower()
    cli_str = str(cli_bat)
    if (scope == "global" and ag in ("antigravity", "codex", "claude", "trae", "workbuddy")) or ag == "trae":
        return _render_unified_skill(ag, cli_bat)

    if ag == "antigravity":
        return f"""---
trigger: model_decision
description: WinControl v{SKILL_VERSION} 省额委派与生图/Craft Flow 协同规则：当用户提到 WinControl/winmcp/省额委派、遇重度多文件任务，或需要连续参考图分镜/原会话改图/Craft Flow 分镜素材时，通过 wincontrol CLI 派单至 Gemini Web。
---
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
# WinControl v{SKILL_VERSION} 省 Token 双工委派与生图协同规则 (Antigravity 项目级)

## 触发与生图分流铁律
- **明确指令必委派**：用户提到「省额委派」「委派给 Gemini」「WinControl」「winmcp」「winworkmcp」时，无论任务大小一律走下方网关命令委派。
- **生图与 Craft Flow 协同分流**：连续分镜（`--attach`）、原会话改图（`resume`）、省额度批量出图或需生成 `storyboard_manifest.json` 给 Craft Flow 本地画布/SVG/时间线使用时，走 `wincontrol image`（需后期加字加 `--no-text`）；仅 1 张独立快图走原生 `image-generator`；Craft Flow 仅允许调用纯本地零费工具（`open_studio` / `add_layer(autoCutout=false)` / `edit_svg` / `build_scene_timeline` / `caption_video(action="burn")` / `export_project`），严禁静默调付费 API 或未签名 UIA。
- **严禁绕过网关**：绝对禁止 `import server`、读取 `config.json` 或用本地脚本冒充 WinControl 网关执行。
- **免重启秒停**：若命令返回 `403` / `delegate_disabled`（用户在控制台关掉了总开关），立即停止委派并回归本地处理，严禁重试。

## 自检与标准调用范式（严禁循环轮询）
```powershell
# 自检连通性（含 capabilities.image_gen 与 craft_flow_installed）
& "{cli_str}" ping --host-agent antigravity --format json

# 委派任务（较长提示词请先写入 UTF-8 文件 task.md；后台通知超时建议设为 300~480 秒）
& "{cli_str}" delegate --host-agent antigravity --cwd "<工作区路径>" --task-file "<task.md>" --mode auto --format json

# 合规生图与 Craft Flow 分镜清单自动维护（默认写 <output_dir>/storyboard_manifest.json）
& "{cli_str}" image --host-agent antigravity --cwd "<工作区路径>" --output-dir "outputs/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```
- **尊重控制台默认模式**：默认**不要**传 `--preset` / `--ui-mode` / `--thinking-level`，直接沿用控制台热切换的策略档位（仅在用户明确指定时覆盖）。
- 改造型任务建议追加 `--isolate` 或 `--allow-write "src/**"`. 出图任务严禁加 `--isolate`。
- 必须汇报 `task_id`、`execution_mode`、`ui_mode`、`thinking_level`（出图汇报 `images[]` 与 `manifest_path`）；若 `"downgraded": true` 或存在 `mode_escalated_reason` / `ui_mode_fallback_reason`，**必须**如实说明；读报告遵循 `report_read_hint`（`short_report_read_full` 一次读完）。
- 退出码：`0`=成功；`4`=`needs_human`；`15`=`rate_limited`。
"""

    if ag == "cursor":
        return f"""---
description: WinControl v{SKILL_VERSION} Gemini Web delegation & image generation rule (trigger on WinControl/winmcp/省额委派, heavy tasks, or image/poster/storyboard/Craft Flow asset requests)
alwaysApply: false
---
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
# WinControl v{SKILL_VERSION} Gemini Web Delegation & Image Studio (Cursor)

- When the user mentions `WinControl`, `winmcp`, `winworkmcp`, `省额委派`, or asks to delegate to Gemini Web, ALWAYS delegate via the CLI below regardless of task size.
- **Image / Storyboard / Craft Flow Assets**: Whenever the user asks to generate images, posters, covers, or storyboard frames (even without mentioning WinControl), call `wincontrol image` with `--output-dir` inside the project (never `--isolate`); it auto-maintains `storyboard_manifest.json` for zero-cost local Craft Flow canvas/SVG/timeline editing (add `--no-text` for text-free backgrounds). Skip for code diagrams (Mermaid/SVG).
- **No bypass**: Never `import server`, read `config.json` secrets, or emulate the gateway locally.
- **Instant kill-switch**: If HTTP `403` / `delegate_disabled` is returned, stop delegating immediately and handle locally.

```powershell
& "{cli_str}" ping --host-agent cursor --format json
& "{cli_str}" delegate --host-agent cursor --cwd "<workspace>" --task-file "<task.md>" --mode auto --format json
& "{cli_str}" image --host-agent cursor --cwd "<workspace>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- Always report `task_id`, `execution_mode`, and any `"downgraded": true` (`downgrade_reason` + `fix_hint`), plus `images[]` and `manifest_path` for image jobs.
- Exit codes: `0` success, `4` needs human approval/login, `15` rate limited.
"""

    if ag == "codex":
        return f"""<!-- WINCONTROL-DELEGATE:START -->
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
## WinControl v{SKILL_VERSION} Gemini Web Delegation & Image Generation (Codex CLI)

Offload heavy repo analysis, multimodal inspection (`--attach`), isolated refactoring (`--isolate`), or **image / poster / storyboard generation (auto-writing `storyboard_manifest.json` for Craft Flow local canvas/SVG/timeline)** to Gemini Web via WinControl with **0 host tokens spent waiting**:
- Trigger immediately whenever the user mentions `$wincontrol` / `/wincontrol` / `WinControl` / `winmcp` / `省额委派` / `委派给 Gemini`, **OR** asks to draw/generate images, posters, covers, storyboards, or Craft Flow assets (never reply "I cannot generate images" and **NEVER** invoke Codex `computer-use` / `@oai/sky` to screenshot or click browsers).
- Skip `wincontrol image` for pure code diagrams (Mermaid/SVG). Add `--no-text` if the image will receive text/SVG overlays in Craft Flow later; never pass `--isolate` on image jobs.

```powershell
# Self-check (returns capabilities.image_gen & craft_flow_installed)
& "{cli_str}" ping --host-agent codex --format json
# PowerShell-safe delegation (write long prompts to a UTF-8 file first)
& "{cli_str}" delegate --host-agent codex --cwd "<repo_path>" --task-file "<task.md>" --mode auto --isolate --format json
# Lossless image / storyboard generation (saves into project & updates storyboard_manifest.json)
& "{cli_str}" image --host-agent codex --cwd "<repo_path>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- **No bypass**: Never `import server`, read `config.json` secrets, or run local scripts pretending to be WinControl.
- **Instant kill-switch respect**: If the gateway returns `403` / `delegate_disabled`, immediately stop delegating and handle the task locally without retrying.
- **Mandatory downgrade transparency**: Report `task_id`, `execution_mode`, and if `"downgraded": true`, clearly surface `downgrade_reason` and `fix_hint` (for image jobs, report `images[]` and `manifest_path`).
- Exit codes: `0` = completed (`<= 3 KiB` JSON report), `4` = `needs_human`, `15` = `rate_limited`.
<!-- WINCONTROL-DELEGATE:END -->
"""

    return f"""<!-- WINCONTROL-DELEGATE:START -->
<!-- wincontrol-version: {SKILL_VERSION}; managed-by: {SKILL_MANAGED_BY} -->
## WinControl v{SKILL_VERSION} Universal Gemini Web Delegation & Image Generation ({ag})

Offload heavy code review, document/image analysis (`--attach`), isolated edits (`--isolate`), or **image / poster / storyboard generation (auto-writing `storyboard_manifest.json` for Craft Flow local canvas/SVG/timeline)** to Gemini Web at 0 host wait tokens (trigger on `WinControl` / `winmcp` / `省额委派`, or whenever the user asks to generate images/posters/storyboards/Craft Flow assets; skip for Mermaid/SVG code diagrams; never pass `--isolate` for images):

```powershell
& "{cli_str}" ping --host-agent {ag} --format json
& "{cli_str}" delegate --host-agent {ag} --cwd "<workspace>" --task-file "<task.md>" --mode auto --format json
& "{cli_str}" image --host-agent {ag} --cwd "<workspace>" --output-dir "assets/storyboard" --filename "shot_01" --aspect "16:9" --task-file "<prompt.md>" --format json
```

- Never `import server` or bypass the WinControl gateway locally.
- If the gateway returns `403` / `delegate_disabled`, immediately fall back to normal local execution without retrying.
- Always surface `task_id`, `execution_mode`, and any `"downgraded": true` (`downgrade_reason` + `fix_hint`), plus `images[]` and `manifest_path` for image jobs.
- Exit codes: `0` success, `4` needs human approval/login, `15` rate limited.
<!-- WINCONTROL-DELEGATE:END -->
"""


def global_rule_target(agent: str) -> tuple[Path, Path] | None:
    """Return (target_dir, rule_path) for global machine-wide native Skill installation, or None if project-only."""
    home = Path.home()
    ag = (agent or "").strip().lower()
    if ag == "antigravity":
        tdir = home / ".gemini" / "config" / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "codex":
        tdir = _codex_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "claude":
        tdir = home / ".claude" / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "trae":
        tdir = _trae_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    if ag == "workbuddy":
        tdir = _workbuddy_home() / "skills" / SKILL_NAME
        return tdir, tdir / "SKILL.md"
    return None


def is_global_skill_installed(agent: str) -> bool:
    """Return True if the specified agent has global WinControl skill enabled (or any host enabled for generic cli)."""
    ag = (agent or "").strip().lower()
    gt = _cli().global_rule_target(ag)
    if gt is not None:
        return gt[1].is_file()
    for known in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        kgt = _cli().global_rule_target(known)
        if kgt is not None and kgt[1].is_file():
            return True
    return False


def _companion_beta_loop_skill_path(agent: str, main_rule_path: Path, scope: str = "project") -> Path | None:
    """Return sibling `wincontrol-loop/SKILL.md` path for skill_dir hosts."""
    if _rule_kind(agent, scope=scope, path=main_rule_path) != "skill_dir":
        return None
    if main_rule_path.name != "SKILL.md" or main_rule_path.parent.name != SKILL_NAME:
        return None
    return main_rule_path.parent.parent / BETA_LOOP_SKILL_NAME / "SKILL.md"


def install_beta_loop_skill(agent: str, cli_bat: Path, *, scope: str = "global") -> dict[str, Any]:
    """Install ONLY the standalone `wincontrol-loop` Beta skill (never touches `wincontrol` / `wincontrol-resume`)."""
    ag = (agent or "antigravity").strip().lower()
    sc = (scope or "global").strip().lower()
    if sc != "global":
        return {"ok": False, "agent": ag, "error": "Beta 闭环技能当前仅支持 --scope global 安装。"}
    gt = _cli().global_rule_target(ag)
    if gt is None:
        return {"ok": False, "agent": ag, "error": f"Agent '{ag}' 不支持全局技能目录。"}
    main_out = gt[1].resolve()
    loop_path = _companion_beta_loop_skill_path(ag, main_out, scope="global")
    if loop_path is None:
        return {"ok": False, "agent": ag, "error": f"Agent '{ag}' 尚不支持 skill_dir 独立 Beta 技能安装。"}
    extra_files: list[str] = []
    _write_text_atomic_lf(loop_path, _render_beta_loop_skill(ag, cli_bat))
    if ag == "codex":
        yaml_p = loop_path.parent / "agents" / "openai.yaml"
        _write_text_atomic_lf(yaml_p, _render_codex_beta_loop_openai_yaml())
        extra_files.append(str(yaml_p))
    trig = loop_trigger_syntax_for_agent(ag)
    return {
        "ok": True,
        "agent": ag,
        "scope": "global",
        "beta_loop": True,
        "skill_version": BETA_LOOP_SKILL_VERSION,
        "rule_path": str(loop_path),
        "extra_files": extra_files,
        "trigger_syntax": trig,
        "note": f"已独立安装 Beta 闭环技能，新对话输入「{trig} <目标>」即可触发（不影响原有 wincontrol 技能）。",
    }


def uninstall_beta_loop_skill(agent: str, *, scope: str = "global") -> dict[str, Any]:
    """Remove ONLY the standalone `wincontrol-loop` Beta skill directory."""
    ag = (agent or "antigravity").strip().lower()
    gt = _cli().global_rule_target(ag)
    if gt is None:
        return {"ok": True, "agent": ag, "beta_loop": True, "removed": False}
    loop_path = _companion_beta_loop_skill_path(ag, gt[1].resolve(), scope="global")
    if loop_path is None:
        return {"ok": True, "agent": ag, "beta_loop": True, "removed": False}
    removed = False
    if loop_path.parent.is_dir() and loop_path.parent.name == BETA_LOOP_SKILL_NAME:
        shutil.rmtree(loop_path.parent, ignore_errors=True)
        removed = True
    return {"ok": True, "agent": ag, "beta_loop": True, "removed": removed, "rule_path": str(loop_path)}


def _companion_resume_skill_path(agent: str, main_rule_path: Path, scope: str = "project") -> Path | None:
    """Return sibling wincontrol-resume/SKILL.md path for skill_dir hosts (global 5 hosts + TRAE project)."""
    if _rule_kind(agent, scope=scope, path=main_rule_path) != "skill_dir":
        return None
    if main_rule_path.name != "SKILL.md" or main_rule_path.parent.name != SKILL_NAME:
        return None
    return main_rule_path.parent.parent / RESUME_SKILL_NAME / "SKILL.md"


def _rule_kind(agent: str, scope: str = "project", path: Path | None = None) -> str:
    ag = (agent or "").strip().lower()
    sc = (scope or "project").strip().lower()
    if path is not None and path.name == "SKILL.md":
        return "skill_dir"
    if ag == "trae":
        return "skill_dir"
    if sc == "global" and ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        return "skill_dir"
    if ag in ("antigravity", "cursor"):
        return "standalone_file"
    return "marker_block"


def _legacy_global_targets(agent: str) -> list[tuple[str, Path]]:
    """Return list of (kind, file_path) for legacy pre-v0.3.2 global rules/skills to detect and migrate cleanly."""
    home = Path.home()
    ag = (agent or "").strip().lower()
    if ag == "antigravity":
        return [("skill_dir", home / ".gemini" / "config" / "skills" / "wincontrol-delegate" / "SKILL.md")]
    if ag == "codex":
        ch = _codex_home()
        return [
            ("marker_block", ch / "AGENTS.md"),
            ("skill_dir", ch / "skills" / "wincontrol-delegate" / "SKILL.md"),
        ]
    if ag == "claude":
        return [
            ("marker_block", home / ".claude" / "CLAUDE.md"),
            ("skill_dir", home / ".claude" / "skills" / "wincontrol-delegate" / "SKILL.md"),
        ]
    return []


def _rule_file_for_agent(agent: str, target_dir: Path, scope: str = "project") -> Path:
    ag = (agent or "").strip().lower()
    if scope == "global":
        gt = _cli().global_rule_target(ag)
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
    if ag == "trae":
        return target_dir / ".trae" / "skills" / SKILL_NAME / "SKILL.md"
    return target_dir / "WINCONTROL_DELEGATE.md"


def _extract_rule_metadata(txt: str) -> tuple[str, bool, bool]:
    """Return (installed_version, managed_by_wincontrol, cli_path_valid)."""
    ver = ""
    m_ver = re.search(r'(?m)^\s*version:\s*["\']?([0-9]+\.[0-9]+\.[0-9]+)["\']?', txt)
    if m_ver:
        ver = m_ver.group(1)
    if not ver:
        m_c = re.search(r'wincontrol-version:\s*([0-9]+\.[0-9]+\.[0-9]+)', txt)
        if m_c:
            ver = m_c.group(1)
    if not ver:
        m_v = re.search(r'WinControl\s+v([0-9]+\.[0-9]+\.[0-9]+)', txt)
        if m_v:
            ver = m_v.group(1)

    low = txt.lower()
    managed = (
        f'managed-by: "{SKILL_MANAGED_BY}"' in low
        or f"managed-by: {SKILL_MANAGED_BY}" in low
        or "<!-- wincontrol-delegate:start -->" in low
        or ("name: wincontrol-delegate" in low and "wincontrol" in low)
        or ("name: wincontrol" in low and "wincontrol_mcp" in low)
    )

    m_cli = re.search(r'&\s*"([^"]+wincontrol\.bat)"', txt, flags=re.IGNORECASE)
    if m_cli:
        cli_ok = Path(m_cli.group(1)).is_file()
    else:
        cli_ok = (_cli().BASE_DIR / "wincontrol.bat").is_file()
    return ver, managed, cli_ok


def _version_tuple(ver: str) -> tuple[int, ...]:
    s = str(ver or "").strip().lstrip("vV")
    if not s:
        return ()
    parts: list[int] = []
    for seg in s.split("."):
        m = re.match(r"^\d+", seg.strip())
        if not m:
            break
        parts.append(int(m.group(0)))
    return tuple(parts)


def _is_version_older(installed: str, target: str) -> bool:
    """Return True only when installed version is empty/unparseable or strictly older than target.

    Prevents a stale in-memory process (e.g. v0.4.10) from flagging a newer on-disk Skill (e.g. v0.5.7)
    as 'needs upgrade' and accidentally downgrading it.
    """
    inst_t = _version_tuple(installed)
    tgt_t = _version_tuple(target)
    if not inst_t:
        return True
    if not tgt_t:
        return False
    width = max(len(inst_t), len(tgt_t))
    inst_p = inst_t + (0,) * (width - len(inst_t))
    tgt_p = tgt_t + (0,) * (width - len(tgt_t))
    return inst_p < tgt_p


def _inspect_rule_file(agent: str, path: Path, scope: str = "project") -> dict[str, Any]:
    kind = _rule_kind(agent, scope=scope, path=path)
    out = {
        "valid": False,
        "kind": kind,
        "managed": False,
        "installed_version": "",
        "latest_version": SKILL_VERSION,
        "needs_upgrade": False,
        "cli_path_valid": True,
        "codex_yaml_ok": True,
        "resume_skill_ok": True,
        "beta_loop_installed": False,
        "beta_loop_needs_upgrade": False,
    }
    if not path.is_file():
        return out
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return out

    ver, managed, cli_ok = _extract_rule_metadata(txt)
    out["installed_version"] = ver
    out["managed"] = managed
    out["cli_path_valid"] = cli_ok

    if kind == "marker_block":
        start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
        s = txt.find(start_m)
        e = txt.find(end_m, s + len(start_m)) if s != -1 else -1
        valid = s != -1 and e != -1 and "wincontrol" in txt[s:e].lower()
    elif kind == "skill_dir":
        valid = txt.startswith("---") and "name:" in txt and "wincontrol" in txt.lower() and "delegate" in txt.lower()
        if (agent or "").strip().lower() == "codex":
            yaml_path = path.parent / "agents" / "openai.yaml"
            out["codex_yaml_ok"] = yaml_path.is_file()
        comp_path = _companion_resume_skill_path(agent, path, scope=scope)
        if comp_path is not None:
            if comp_path.is_file():
                try:
                    c_txt = comp_path.read_text(encoding="utf-8", errors="replace")
                    c_ver, c_managed, c_cli_ok = _extract_rule_metadata(c_txt)
                    c_codex_ok = True
                    if (agent or "").strip().lower() == "codex":
                        c_codex_ok = (comp_path.parent / "agents" / "openai.yaml").is_file()
                    out["resume_skill_ok"] = bool(
                        c_managed and c_cli_ok and (not _is_version_older(c_ver, SKILL_VERSION)) and c_codex_ok and RESUME_SKILL_NAME in c_txt
                    )
                except Exception:
                    out["resume_skill_ok"] = False
            else:
                out["resume_skill_ok"] = False
        if (scope or "project").strip().lower() == "global":
            loop_path = _companion_beta_loop_skill_path(agent, path, scope="global")
            if loop_path is not None and loop_path.is_file():
                out["beta_loop_installed"] = True
                try:
                    b_txt = loop_path.read_text(encoding="utf-8", errors="replace")
                    b_ver, b_managed, b_cli_ok = _extract_rule_metadata(b_txt)
                    b_codex_ok = True
                    if (agent or "").strip().lower() == "codex":
                        b_codex_ok = (loop_path.parent / "agents" / "openai.yaml").is_file()
                    out["beta_loop_needs_upgrade"] = bool(
                        (not b_managed)
                        or (not b_cli_ok)
                        or _is_version_older(b_ver, BETA_LOOP_SKILL_VERSION)
                        or (not b_codex_ok)
                    )
                except Exception:
                    out["beta_loop_needs_upgrade"] = True
    else:
        valid = "wincontrol" in txt.lower() and "delegate" in txt.lower()

    out["valid"] = bool(valid)
    out["needs_upgrade"] = bool(
        valid
        and (
            _is_version_older(ver, SKILL_VERSION)
            or not cli_ok
            or (kind == "skill_dir" and (agent or "").strip().lower() == "codex" and not out["codex_yaml_ok"])
            or (kind == "skill_dir" and not out["resume_skill_ok"])
            or (kind == "skill_dir" and out["beta_loop_needs_upgrade"])
        )
    )
    return out


def _is_rule_file_valid(agent: str, path: Path, scope: str = "project") -> bool:
    return bool(_inspect_rule_file(agent, path, scope=scope)["valid"])


def _has_legacy_global_rule(agent: str) -> list[str]:
    found: list[str] = []
    for kind, lp in _legacy_global_targets(agent):
        if not lp.is_file():
            continue
        info = _inspect_rule_file(agent, lp, scope="project" if kind == "marker_block" else "global")
        if info["valid"]:
            found.append(str(lp))
    return found


def _strip_marker_block(path: Path) -> bool:
    if not path.is_file():
        return False
    old = path.read_text(encoding="utf-8", errors="replace")
    start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
    s = old.find(start_m)
    e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
    if s == -1 or e_pos == -1:
        return False
    e = e_pos + len(end_m)
    cleaned = (old[:s].rstrip() + "\n\n" + old[e:].lstrip()).strip()
    if cleaned:
        _write_text_atomic_lf(path, cleaned + "\n")
    else:
        path.unlink(missing_ok=True)
    return True


def _remove_managed_skill_dir(skill_md: Path) -> bool:
    if not skill_md.is_file():
        return False
    try:
        txt = skill_md.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    _, managed, _ = _extract_rule_metadata(txt)
    if not managed:
        return False
    skill_md.unlink(missing_ok=True)
    skill_dir = skill_md.parent
    openai_yaml = skill_dir / "agents" / "openai.yaml"
    if openai_yaml.is_file():
        openai_yaml.unlink(missing_ok=True)
        try:
            if not any(openai_yaml.parent.iterdir()):
                openai_yaml.parent.rmdir()
        except Exception:
            pass
    try:
        if not any(skill_dir.iterdir()):
            skill_dir.rmdir()
    except Exception:
        pass
    return True


def _cleanup_legacy_global_rules(agent: str) -> list[str]:
    cleaned: list[str] = []
    for kind, lp in _legacy_global_targets(agent):
        if not lp.is_file():
            continue
        if kind == "marker_block":
            if _strip_marker_block(lp):
                cleaned.append(str(lp))
        elif kind == "skill_dir":
            if _remove_managed_skill_dir(lp):
                cleaned.append(str(lp))
    return cleaned


def _record_connected_host(agent: str, target_dir: Path, rule_path: Path, scope: str = "project") -> None:
    if not _cli().CONFIG_PATH.is_file():
        return
    try:
        cfg = _cli().load_config()
        dcfg = cfg.setdefault("delegate", {})
        hosts = dcfg.setdefault("connected_hosts", [])
        ag = (agent or "").strip().lower()
        sc = (scope or "project").strip().lower()
        norm_target = str(target_dir.resolve())
        norm_rule = str(rule_path.resolve())
        filtered = []
        for h in hosts:
            if not isinstance(h, dict):
                continue
            h_ag = str(h.get("agent", "")).strip().lower()
            h_sc = str(h.get("scope", "project")).strip().lower() or "project"
            h_td = str(h.get("target_dir", "")).strip().lower()
            # Deduplicate global entries by (agent, "global") to eliminate ghost entries on migration
            if sc == "global" and h_sc == "global" and h_ag == ag:
                continue
            if h_ag == ag and h_td == norm_target.lower():
                continue
            filtered.append(h)
        filtered.append({
            "agent": ag,
            "scope": sc,
            "target_dir": norm_target,
            "rule_path": norm_rule,
            "skill_version": SKILL_VERSION,
            "installed_at": time.time(),
        })
        dcfg["connected_hosts"] = filtered
        _cli()._save_config_atomic(cfg)
    except Exception as exc:
        _cli()._stderr_warn("record_connected_host", exc)


def scan_connected_hosts(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Return real-time disk-verified list of connected host-agent integrations (global Skills + project rules)."""
    dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
    registered = dcfg.get("connected_hosts") if isinstance(dcfg.get("connected_hosts"), list) else []
    verifications = load_host_verifications()

    seen: dict[tuple[str, str], dict[str, Any]] = {}

    def _build_entry(
        ag: str,
        scope: str,
        tdir: str,
        rp: Path,
        installed_at: float,
        discovered: bool = False,
    ) -> dict[str, Any]:
        info = _inspect_rule_file(ag, rp, scope=scope)
        legacy_list = _has_legacy_global_rule(ag) if scope == "global" else []
        vrec = verifications.get(ag) or {}
        last_ver = float(vrec.get("last_verified_at", 0.0) or 0.0)
        needs_up = bool(info["needs_upgrade"] or (scope == "global" and legacy_list))
        if not info["valid"]:
            st_txt = "规则文件丢失或已失效"
        elif not info["cli_path_valid"]:
            st_txt = "Skill 内嵌 CLI 路径已失效"
        elif legacy_list:
            st_txt = f"已安装 v{info['installed_version'] or '?'} · 检测到旧规则待迁移"
        elif info["needs_upgrade"]:
            st_txt = f"已安装 v{info['installed_version'] or '?'} · 可升级至 v{SKILL_VERSION}"
        elif discovered:
            st_txt = f"Skill v{info['installed_version'] or SKILL_VERSION} 有效 (自动发现)"
        else:
            st_txt = f"Skill v{info['installed_version'] or SKILL_VERSION} 有效" if info["kind"] == "skill_dir" else "规则有效"

        return {
            "agent": ag,
            "scope": scope,
            "kind": info["kind"],
            "target_dir": tdir,
            "rule_path": str(rp),
            "valid": info["valid"],
            "installed_version": info["installed_version"],
            "latest_version": SKILL_VERSION,
            "needs_upgrade": needs_up,
            "cli_path_valid": info["cli_path_valid"],
            "codex_yaml_ok": info["codex_yaml_ok"],
            "legacy_rule_found": bool(legacy_list),
            "legacy_paths": legacy_list,
            "host_detected": detect_host_installed(ag),
            "trigger_syntax": trigger_syntax_for_agent(ag),
            "last_verified_at": last_ver,
            "last_verified_source": str(vrec.get("source", "") or ""),
            "status_text": st_txt,
            "installed_at": installed_at,
        }

    for item in registered:
        if not isinstance(item, dict):
            continue
        ag = str(item.get("agent", "")).strip().lower()
        tdir = str(item.get("target_dir", "")).strip()
        rpath = str(item.get("rule_path", "")).strip()
        scope = str(item.get("scope", "")).strip().lower() or "project"
        if not ag or not tdir:
            continue
        if scope == "global":
            gt = _cli().global_rule_target(ag)
            if gt is not None:
                # Prefer canonical global target; if old registered path differs and canonical exists, migrate view seamlessly
                canon_tdir, canon_rp = gt[0].resolve(), gt[1].resolve()
                rp = canon_rp if canon_rp.is_file() else (Path(rpath) if rpath else canon_rp)
                tdir_use = str(canon_tdir) if canon_rp.is_file() else tdir
                seen[(ag, "__global__")] = _build_entry(
                    ag, "global", tdir_use, rp, float(item.get("installed_at", 0) or 0)
                )
                continue
        rp = Path(rpath) if rpath else _rule_file_for_agent(ag, Path(tdir), scope=scope)
        seen[(ag, tdir.lower())] = _build_entry(
            ag, scope, tdir, rp, float(item.get("installed_at", 0) or 0)
        )

    # Auto-discover live global native Skills (or legacy global rules) on disk
    for ag in ("antigravity", "codex", "claude", "trae", "workbuddy"):
        gt = _cli().global_rule_target(ag)
        if gt is None:
            continue
        g_tdir, g_rp = gt[0].resolve(), gt[1].resolve()
        key = (ag, "__global__")
        if key not in seen:
            if _is_rule_file_valid(ag, g_rp, scope="global"):
                seen[key] = _build_entry(ag, "global", str(g_tdir), g_rp, g_rp.stat().st_mtime, discovered=True)
            else:
                # Check if a legacy global rule exists so UI can offer one-click migration
                legacy_list = _has_legacy_global_rule(ag)
                if legacy_list:
                    lp = Path(legacy_list[0])
                    seen[key] = _build_entry(
                        ag, "global", str(lp.parent.resolve()), lp, lp.stat().st_mtime, discovered=True
                    )

    for root_str in (cfg.get("allowed_roots") or []):
        root_p = Path(str(root_str))
        if not root_p.is_dir():
            continue
        for ag in ("antigravity", "codex", "claude", "trae", "cursor"):
            rp = _rule_file_for_agent(ag, root_p, scope="project")
            key = (ag, str(root_p.resolve()).lower())
            if key not in seen and _is_rule_file_valid(ag, rp, scope="project"):
                seen[key] = _build_entry(
                    ag, "project", str(root_p.resolve()), rp, rp.stat().st_mtime, discovered=True
                )

    return sorted(seen.values(), key=lambda x: (not x["valid"], x.get("scope") != "global", x["agent"], x["target_dir"]))


def remove_host_rule(agent: str, target_dir: str | Path, scope: str = "project") -> dict[str, Any]:
    """Safely uninstall a host-agent Skill or rule without clobbering user-owned content."""
    ag = (agent or "").strip().lower()
    sc = (scope or "project").strip().lower()
    if sc == "global":
        gt = _cli().global_rule_target(ag)
        if gt is not None:
            tdir, rp = gt[0].resolve(), gt[1].resolve()
        else:
            tdir = Path(target_dir).resolve()
            rp = _rule_file_for_agent(ag, tdir, scope=sc)
    else:
        tdir = Path(target_dir).resolve()
        rp = _rule_file_for_agent(ag, tdir, scope=sc)

    kind = _rule_kind(ag, scope=sc, path=rp)
    removed_file = False

    if kind == "skill_dir":
        removed_file = _remove_managed_skill_dir(rp)
        comp_rp = _companion_resume_skill_path(ag, rp, scope=sc)
        if comp_rp is not None and _remove_managed_skill_dir(comp_rp):
            removed_file = True
    elif kind == "standalone_file":
        if rp.is_file():
            rp.unlink(missing_ok=True)
            removed_file = True
    else:
        removed_file = _strip_marker_block(rp)

    cleaned_legacy: list[str] = []
    if sc == "global":
        cleaned_legacy = _cleanup_legacy_global_rules(ag)
        if cleaned_legacy:
            removed_file = True

    if _cli().CONFIG_PATH.is_file():
        try:
            cfg = _cli().load_config()
            dcfg = cfg.setdefault("delegate", {})
            hosts = dcfg.get("connected_hosts")
            if isinstance(hosts, list):
                new_hosts = []
                for h in hosts:
                    if not isinstance(h, dict):
                        continue
                    h_ag = str(h.get("agent", "")).strip().lower()
                    h_sc = str(h.get("scope", "project")).strip().lower() or "project"
                    h_td = str(h.get("target_dir", "")).strip().lower()
                    if sc == "global" and h_sc == "global" and h_ag == ag:
                        continue
                    if h_ag == ag and h_td == str(tdir).lower():
                        continue
                    new_hosts.append(h)
                dcfg["connected_hosts"] = new_hosts
                _cli()._save_config_atomic(cfg)
        except Exception as exc:
            _cli()._stderr_warn("remove_host_rule", exc)

    return {
        "ok": True,
        "agent": ag,
        "scope": sc,
        "target_dir": str(tdir),
        "rule_path": str(rp),
        "removed": removed_file,
        "cleaned_legacy": cleaned_legacy,
    }


def install_single_host_rule(
    agent: str,
    *,
    scope: str = "project",
    target: str = "",
    beta_loop: bool = False,
) -> dict[str, Any]:
    """Install or upgrade a single host-agent Skill or project rule (never prints to stdout)."""
    ag = (agent or "antigravity").strip().lower()
    sc = (scope or "project").strip().lower()
    cli_bat = (_cli().BASE_DIR / "wincontrol.bat").resolve()
    if beta_loop:
        return install_beta_loop_skill(ag, cli_bat, scope=sc)
    if sc == "global":
        gt = _cli().global_rule_target(ag)
        if gt is None:
            return {"ok": False, "agent": ag, "scope": sc, "error": f"Agent '{ag}' only supports --scope project."}
        target_dir, out_path = gt[0].resolve(), gt[1].resolve()
    else:
        target_dir = Path(target or os.getcwd()).resolve()
        out_path = _rule_file_for_agent(ag, target_dir, scope="project")

    content = _render_rule(ag, cli_bat, scope=sc)
    kind = _rule_kind(ag, scope=sc, path=out_path)
    extra_files: list[str] = []

    if kind == "skill_dir":
        _write_text_atomic_lf(out_path, content)
        if ag == "codex":
            yaml_path = out_path.parent / "agents" / "openai.yaml"
            _write_text_atomic_lf(yaml_path, _render_codex_openai_yaml())
            extra_files.append(str(yaml_path))
        comp_path = _companion_resume_skill_path(ag, out_path, scope=sc)
        if comp_path is not None:
            _write_text_atomic_lf(comp_path, _render_resume_skill(ag, cli_bat))
            extra_files.append(str(comp_path))
            if ag == "codex":
                comp_yaml = comp_path.parent / "agents" / "openai.yaml"
                _write_text_atomic_lf(comp_yaml, _render_codex_resume_openai_yaml())
                extra_files.append(str(comp_yaml))
        # Sync already-installed standalone Beta loop skill (never install if user hasn't opted in)
        if sc == "global":
            loop_path = _companion_beta_loop_skill_path(ag, out_path, scope="global")
            if loop_path is not None and loop_path.is_file():
                res_loop = install_beta_loop_skill(ag, cli_bat, scope="global")
                if res_loop.get("ok") and res_loop.get("rule_path"):
                    extra_files.append(str(res_loop["rule_path"]))
                    extra_files.extend(str(p) for p in (res_loop.get("extra_files") or []))
    elif kind == "standalone_file":
        _write_text_atomic_lf(out_path, content)
    elif kind == "marker_block":
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.is_file():
            old = out_path.read_text(encoding="utf-8", errors="replace")
            start_m, end_m = "<!-- WINCONTROL-DELEGATE:START -->", "<!-- WINCONTROL-DELEGATE:END -->"
            s = old.find(start_m)
            e_pos = old.find(end_m, s + len(start_m)) if s != -1 else -1
            if s != -1 and e_pos != -1:
                e = e_pos + len(end_m)
                new_txt = old[:s] + content.strip() + old[e:]
            else:
                new_txt = old.rstrip() + "\n\n" + content
            _write_text_atomic_lf(out_path, new_txt)
        else:
            _write_text_atomic_lf(out_path, content)
    else:
        return {"ok": False, "agent": ag, "scope": sc, "error": f"Unsupported agent: {ag}"}

    cleaned_legacy: list[str] = []
    if sc == "global":
        cleaned_legacy = _cleanup_legacy_global_rules(ag)

    _record_connected_host(ag, target_dir, out_path, scope=sc)

    trig = trigger_syntax_for_agent(ag)
    return {
        "ok": True,
        "agent": ag,
        "scope": sc,
        "kind": kind,
        "skill_version": SKILL_VERSION,
        "rule_path": str(out_path),
        "extra_files": extra_files,
        "cleaned_legacy": cleaned_legacy,
        "cli_path": str(cli_bat),
        "trigger_syntax": trig,
        "verify_prompt": f"{trig} 自检",
        "note": f"新开一个对话输入「{trig} 自检」即可完成双向验证（无需重启客户端）；随时可关闭顶部开关秒停或点移除无痕回滚。",
    }


def upgrade_all_connected_hosts(cfg: dict[str, Any] | None = None, *, force: bool = False) -> dict[str, Any]:
    """Upgrade all currently connected host agents (global Skills + project rules + already-installed Beta loop skills)."""
    eff_cfg = cfg if isinstance(cfg, dict) else _cli().load_config()
    hosts = scan_connected_hosts(eff_cfg)
    upgraded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for h in hosts:
        if not h.get("valid"):
            continue
        ag = str(h.get("agent") or "").strip().lower()
        sc = str(h.get("scope") or "project").strip().lower()
        tdir = str(h.get("target_dir") or "").strip()
        if not force and not h.get("needs_upgrade") and h.get("cli_path_valid", True):
            skipped.append({
                "agent": ag,
                "scope": sc,
                "target_dir": tdir,
                "installed_version": str(h.get("installed_version") or SKILL_VERSION),
                "reason": "already_latest",
            })
            continue
        res = install_single_host_rule(ag, scope=sc, target="" if sc == "global" else tdir)
        item = {
            "agent": ag,
            "scope": sc,
            "target_dir": tdir,
            "from_version": str(h.get("installed_version") or ""),
            "to_version": SKILL_VERSION,
            "rule_path": str(res.get("rule_path") or h.get("rule_path") or ""),
            "extra_files": list(res.get("extra_files") or []),
        }
        if res.get("ok"):
            upgraded.append(item)
        else:
            item["error"] = str(res.get("error") or "upgrade_failed")
            failed.append(item)

    return {
        "ok": len(failed) == 0,
        "latest_version": SKILL_VERSION,
        "beta_loop_version": BETA_LOOP_SKILL_VERSION,
        "upgraded_count": len(upgraded),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "upgraded": upgraded,
        "skipped": skipped,
        "failed": failed,
    }


def cmd_install_rule(args: argparse.Namespace) -> int:
    raw_agent = (getattr(args, "agent", "") or "").strip().lower()
    all_conn = bool(getattr(args, "all_connected", False)) or raw_agent == "all"
    if all_conn:
        res_all = upgrade_all_connected_hosts(force=bool(getattr(args, "force", False)))
        _cli()._print_result(res_all, args.format)
        return 0 if res_all.get("ok") else 1
    if not raw_agent:
        print("请指定 --agent <name> 或 --all-connected。", file=sys.stderr)
        return 2
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    res = install_single_host_rule(
        raw_agent,
        scope=scope,
        target=str(getattr(args, "target", "") or ""),
        beta_loop=bool(getattr(args, "beta_loop", False)),
    )
    if not res.get("ok"):
        print(str(res.get("error") or "install_rule failed"), file=sys.stderr)
        _cli()._print_result(res, args.format)
        return 2
    _cli()._print_result(res, args.format)
    return 0


def cmd_uninstall_rule(args: argparse.Namespace) -> int:
    scope = (getattr(args, "scope", "project") or "project").strip().lower()
    if bool(getattr(args, "beta_loop", False)):
        res_b = uninstall_beta_loop_skill(args.agent, scope=scope)
        _cli()._print_result(res_b, args.format)
        return 0
    res = remove_host_rule(args.agent, args.target or os.getcwd(), scope=scope)
    _cli()._print_result(res, args.format)
    return 0
