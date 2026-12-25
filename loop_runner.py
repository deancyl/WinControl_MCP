"""WinControl_MCP Dual-Brain Beta Loop Runner (split from delegate_cli.py).

Handles baseline git probing, local verification & diff collection, web prompt
assembly, and multi-round `cmd_loop` orchestration. Shared/monkeypatchable symbols
are resolved dynamically via `_cli()` to preserve 100% test compatibility.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from runtime_common import CREATE_NO_WINDOW


def _cli() -> Any:
    mod = sys.modules.get("delegate_cli")
    if mod is not None:
        return mod
    import delegate_cli
    return delegate_cli


def _probe_baseline_git(cwd: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"is_repo": False, "head": "", "dirty_files": []}
    if not cwd.is_dir():
        return info
    try:
        r_head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_head.returncode != 0:
            return info
        info["is_repo"] = True
        info["head"] = r_head.stdout.strip()
        r_st = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_st.returncode == 0:
            dirty = [ln.strip() for ln in r_st.stdout.splitlines() if ln.strip()][:20]
            info["dirty_files"] = dirty
    except Exception:
        pass
    return info


def _format_live_model_label(model_val: Any, is_resume_turn: bool = False) -> str:
    label = str(model_val or "").strip()
    if label:
        return label
    return "session_inherited" if is_resume_turn else "default"


_TEST_FILE_RE = re.compile(r"\b([A-Za-z0-9_./\\-]*test[A-Za-z0-9_.-]*\.py)\b", re.IGNORECASE)
_UNITTEST_MOD_RE = re.compile(r"(?:unittest\s+)(?:discover\b)?([^\n;&|]*)", re.IGNORECASE)
_UNITTEST_FAIL_RE = re.compile(r"failures=(\d+)|errors=(\d+)", re.IGNORECASE)
_PYTEST_FAIL_RE = re.compile(r"\b(\d+)\s+failed\b", re.IGNORECASE)


def _infer_test_forbid_patterns(verify_cmd: str, cwd: Path) -> list[str]:
    """Derive anti-test-tampering `forbid_write` globs from `verify_cmd`."""
    raw = str(verify_cmd or "").strip()
    if not raw:
        return []
    pats: list[str] = []
    for m in _TEST_FILE_RE.finditer(raw):
        tok = m.group(1).replace("\\", "/").lstrip("./")
        if tok and tok not in pats:
            pats.append(tok)
    for m in _UNITTEST_MOD_RE.finditer(raw):
        tail = m.group(1) or ""
        for tok in tail.split():
            if tok.startswith("-") or "/" in tok or "\\" in tok:
                continue
            cand = tok.replace(".", "/")
            if not cand.endswith(".py") and (cwd / f"{cand}.py").is_file():
                g = f"{cand}.py"
                if g not in pats:
                    pats.append(g)
            elif cand.startswith("test_") or cand.endswith("_test"):
                g = f"{cand}.py" if not cand.endswith(".py") else cand
                if g not in pats:
                    pats.append(g)
    low = raw.lower()
    if ("pytest" in low or "unittest" in low) and (cwd / "tests").is_dir():
        if "tests/**" not in pats:
            pats.append("tests/**")
    return pats


def _parse_failed_checks_count(output: str, exit_code: int) -> int | None:
    if exit_code == 0:
        return 0
    total = 0
    found = False
    for m in _UNITTEST_FAIL_RE.finditer(output or ""):
        found = True
        total += int(m.group(1) or 0) + int(m.group(2) or 0)
    if found:
        return total
    m2 = _PYTEST_FAIL_RE.search(output or "")
    if m2:
        return int(m2.group(1))
    return 1


_NOISE_ARTIFACT_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _is_ignorable_verify_artifact(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    if any(p in _NOISE_ARTIFACT_PARTS for p in parts):
        return True
    return parts[-1].endswith((".pyc", ".pyo"))


def _run_local_verify_and_diff(
    run_cwd: Path,
    verify_cmd: str,
    loop_id: str,
    *,
    allow_write: list[str] | None = None,
    forbid_write: list[str] | None = None,
    base_ref: str = "HEAD",
    timeout_sec: int = 180,
) -> dict[str, Any]:
    """Independently run `verify_cmd` locally (0 LLM tokens), collect git diff/patch, and enforce write fences."""
    res: dict[str, Any] = {
        "verify_exit_code": None,
        "failed_checks": None,
        "error_tail": "",
        "files_changed": [],
        "diff_stat": "",
        "patch_path": "",
        "scope_violation": "",
    }
    if verify_cmd and str(verify_cmd).strip():
        cmd_s = str(verify_cmd).strip()
        try:
            if os.name == "nt":
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", cmd_s],
                    cwd=str(run_cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                    creationflags=CREATE_NO_WINDOW,
                )
            else:
                proc = subprocess.run(
                    cmd_s,
                    shell=True,
                    cwd=str(run_cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            res["verify_exit_code"] = int(proc.returncode)
            res["failed_checks"] = _parse_failed_checks_count(combined, int(proc.returncode))
            if proc.returncode != 0:
                res["error_tail"] = combined[-600:]
        except subprocess.TimeoutExpired:
            res["verify_exit_code"] = 124
            res["failed_checks"] = 1
            res["error_tail"] = f"verify_cmd timed out after {timeout_sec}s"
        except Exception as exc:
            res["verify_exit_code"] = 1
            res["failed_checks"] = 1
            res["error_tail"] = f"verify_cmd execution error: {exc}"

    # Git diff, changed files, write-fence scope check, and patch export
    try:
        rc_st, st_out, _ = _cli().worktree_iso._run_git(["status", "--porcelain"], run_cwd)
        changed: list[str] = []
        if rc_st == 0 and st_out.strip():
            for line in st_out.splitlines():
                if len(line) < 4:
                    continue
                fp_part = line[3:].strip()
                if " -> " in fp_part:
                    fp_part = fp_part.split(" -> ", 1)[1].strip()
                fp_part = fp_part.strip('"').replace("\\", "/")
                if fp_part and not _is_ignorable_verify_artifact(fp_part) and fp_part not in changed:
                    changed.append(fp_part)
        # Also include commits ahead of base_ref if Web committed
        rc_dc, dc_out, _ = _cli().worktree_iso._run_git(["diff", "--name-only", f"{base_ref}..HEAD"], run_cwd)
        if rc_dc == 0 and dc_out.strip():
            for line in dc_out.splitlines():
                fp_c = line.strip().replace("\\", "/")
                if fp_c and fp_c not in changed:
                    changed.append(fp_c)
        res["files_changed"] = changed[:40]

        if changed:
            # Enforce write fences (anti-test-tampering & allow_write boundary)
            if allow_write or forbid_write:
                violated: list[str] = []
                for rel in changed:
                    ok_f, _ = _cli().task_bus.check_write_fence(
                        run_cwd / rel, run_cwd, allow_write or [], forbid_write or []
                    )
                    if not ok_f:
                        violated.append(rel)
                if violated:
                    res["scope_violation"] = "越界修改受保护文件: " + ", ".join(violated[:8])

            rc_stat, stat_out, _ = _cli().worktree_iso._run_git(["diff", "--stat", base_ref], run_cwd)
            if rc_stat != 0 or not stat_out.strip():
                rc_stat, stat_out, _ = _cli().worktree_iso._run_git(["diff", "--stat"], run_cwd)
            if rc_stat == 0 and stat_out.strip():
                res["diff_stat"] = stat_out.strip()[:800]

            patch_dir = _cli().RUNTIME_DIR / "patches"
            patch_dir.mkdir(parents=True, exist_ok=True)
            patch_file = patch_dir / f"{loop_id}.patch"
            rc_p, p_out, _ = _cli().worktree_iso._run_git(["diff", base_ref], run_cwd)
            if rc_p != 0 or not p_out.strip():
                rc_p, p_out, _ = _cli().worktree_iso._run_git(["diff"], run_cwd)
            if rc_p == 0 and p_out.strip():
                patch_file.write_text(p_out, encoding="utf-8")
                res["patch_path"] = str(patch_file)
    except Exception:
        pass
    return res


def _build_loop_web_prompt(lp: dict[str, Any], summary: str, evidence_text: str = "") -> str:
    r_idx = int(lp.get("round_index", 0) or 0) + 1
    r_max = int(lp.get("max_rounds", 3) or 3)
    e_idx = int(lp.get("evidence_index", 0) or 0)
    e_max = int(lp.get("max_evidence_rounds", 2) or 2)
    final_ev = bool(lp.get("pending_final_evidence_turn", False))
    role_mode = str(lp.get("role_mode", "web_readonly") or "web_readonly").strip().lower()
    is_lead = role_mode == "web_lead"
    eff_dir = str(lp.get("worktree_path") or lp.get("cwd") or "")
    verify_cmd = str(lp.get("verify_cmd", "") or "").strip()
    cur_summary = str(summary or "").strip()
    cur_evidence = str(evidence_text or "").strip()

    role_tag = "主导开发 web_lead（隔离副本可读写）" if is_lead else "只读参谋 web_readonly"
    web_turn_no = len(list(lp.get("rounds") or [])) + 1
    if final_ev:
        header = f"[WinControl Beta 双脑闭环 · Web 第 {web_turn_no} 轮（最终补证据收口轮 · 证据 {e_idx}/{e_max}） | 角色：{role_tag}]"
    else:
        header = f"[WinControl Beta 双脑闭环 · Web 第 {web_turn_no} 轮 | 开发 {r_idx}/{r_max} | 补证据 {e_idx}/{e_max} | 角色：{role_tag}]"

    parts = [
        header,
        f"工作区：{eff_dir}",
        f"总目标：{lp.get('goal', '')}",
    ]
    if verify_cmd:
        parts.append(
            f"验收命令（{'完成后本地网关会自动独立重跑' if is_lead else '由本地 Agent 实际执行'}）：`{verify_cmd}`"
        )
    if is_lead:
        allow_w = list(lp.get("allow_write") or [])
        forbid_w = list(lp.get("forbid_write") or [])
        if allow_w:
            parts.append(f"允许修改范围 (`allow_write`)：{', '.join(allow_w)}")
        if forbid_w:
            parts.append(f"禁止修改围栏 (`forbid_write`，防改测试作弊)：{', '.join(forbid_w)}")

    # Auto carry-over the latest recorded local outcome/evidence so Web never loses context across turns.
    prev_recorded: dict[str, Any] | None = None
    for item in reversed(list(lp.get("rounds") or [])):
        if isinstance(item, dict) and str(item.get("kind", "") or "") in ("evidence", "round"):
            prev_recorded = item
            break
    if prev_recorded:
        prev_lines: list[str] = []
        p_kind = "补证据" if prev_recorded.get("kind") == "evidence" else "本地执行"
        p_sum = str(prev_recorded.get("local_summary", "") or "").strip()
        if p_sum and p_sum != cur_summary and p_sum != cur_evidence:
            prev_lines.append(f"- 上一轮{p_kind}摘要：{p_sum}")
        p_files = [str(x).strip() for x in (prev_recorded.get("files_changed") or []) if str(x).strip()]
        if p_files:
            prev_lines.append(f"- 改动文件：{', '.join(p_files[:15])}")
        if prev_recorded.get("verify_exit_code") is not None:
            fc = prev_recorded.get("failed_checks")
            fc_note = f"，failed_checks={fc}" if fc is not None else ""
            prev_lines.append(f"- 验收退出码：{prev_recorded.get('verify_exit_code')}{fc_note}")
        p_err = str(prev_recorded.get("error_tail", "") or "").strip()
        if p_err:
            prev_lines.append(f"- 失败输出尾部：\n```text\n{p_err[:600]}\n```")
        if prev_lines:
            parts.append("上一轮本地记录（网关自动回带）：\n" + "\n".join(prev_lines))

    if cur_summary:
        parts.append(f"本地本轮进展/思考：\n{cur_summary[:2500]}")
    if cur_evidence:
        parts.append(f"补充客观证据：\n{cur_evidence[:6000]}")

    extra_rule = (
        "\n4. **本轮为最终补证据收口轮**：请直接基于已有证据给出最严谨的根因结论、验证与修复建议（明确标注“已核实 / 高概率 / 待确认”），避免再次无结论停留在 `need_evidence`。"
        if final_ev
        else "\n4. **反草率收口规则**：请逐项核对上一轮提出的问题/缺口是否已闭合、是否存在未证伪假说或未实测验证的推测/P0 风险。只要仍有关键缺口、矛盾或需要本地复测确认，**必须保持 `need_evidence` 或 `continue`，严禁草率输出 `converged`**。"
    )
    if is_lead:
        parts.append(
            "硬约束：\n"
            "1. 你当前处于 `web_lead` 主导开发模式：请直接在上述隔离副本工作区中读代码、做最小精确修改，并尽量自测确认通过；**严禁触碰 `forbid_write` 测试/保护文件，也不要偏离总目标做无关重构**。\n"
            "2. 网关会在你汇报完成后独立重跑验收命令并校验改动围栏；请勿虚报已通过，未解决或遇阻请如实将 verdict 设为 `continue` 或 `blocked`。\n"
            "3. 回复末尾**必须**附上如下 JSON 代码块：\n"
            "```wincontrol-loop\n"
            '{"verdict":"continue|converged|need_evidence|blocked","has_p0":false,"summary":"一句话结论","next_actions":["下一步建议1"],"need_files":[]}\n'
            "```"
            f"{extra_rule}"
        )
    else:
        parts.append(
            "硬约束：\n"
            "1. 你当前处于 `web_readonly` 只读参谋模式，网关已拦截写盘/删除/执行工具；请仅使用只读工具查看代码与 Git 状态，给出精确分析与修改建议。\n"
            "2. 请勿盲目宣称已修复；如果缺少关键文件或运行输出，请把 verdict 设为 `need_evidence` 并列出 `need_files`。\n"
            "3. 回复末尾**必须**附上如下 JSON 代码块：\n"
            "```wincontrol-loop\n"
            '{"verdict":"continue|converged|need_evidence|blocked","has_p0":false,"summary":"一句话结论","next_actions":["下一步建议1"],"need_files":[]}\n'
            "```"
            f"{extra_rule}"
        )
    return "\n\n".join(parts)


def cmd_loop(args: argparse.Namespace) -> int:
    """Beta host-driven dual-brain closed-loop orchestrator (`wincontrol loop ...`)."""
    import loop_bus

    sub_cmd = str(getattr(args, "loop_cmd", "") or "").strip().lower()
    fmt = getattr(args, "format", "json") or "json"
    cfg = _cli().load_config()
    gw = _cli().GatewayClient(cfg)

    if sub_cmd == "status":
        target_id = str(getattr(args, "loop_id", "") or "").strip()
        cwd_hint = str(getattr(args, "cwd", "") or os.getcwd())
        if not target_id:
            ok, res = gw.loop_list(limit=int(getattr(args, "limit", 15) or 15))
            if not ok:
                _cli()._print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
                return 1
            _cli()._print_result(res, fmt)
            return 0
        ok, res = gw.loop_get(target_id, cwd=cwd_hint if target_id.lower() == "last" else "")
        if not ok or not isinstance(res, dict):
            _cli()._print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        view = res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {})
        _cli()._print_result(view, fmt)
        return 0

    if sub_cmd == "start":
        goal = str(getattr(args, "goal", "") or "").strip()
        if getattr(args, "goal_file", ""):
            goal = Path(args.goal_file).read_text(encoding="utf-8").strip()
        if not goal:
            _cli()._print_result({"ok": False, "error": "必须提供 --goal 或 --goal-file", "exit_code": 2}, fmt)
            return 2
        target_cwd = Path(getattr(args, "cwd", "") or os.getcwd()).resolve()
        dcfg_s = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        req_role = str(getattr(args, "role_mode", "") or dcfg_s.get("beta_loop_role_mode") or "web_readonly").strip().lower()
        if req_role not in loop_bus.VALID_ROLE_MODES:
            req_role = "web_readonly"
        verify_s = str(getattr(args, "verify", "") or "").strip()
        if req_role == "web_lead" and not verify_s:
            _cli()._print_result({
                "ok": False,
                "error_code": "verify_required_for_web_lead",
                "error": "web_lead 省额主力模式必须指定 --verify 验收命令（防降质/防偏移铁闸），或改用 --role-mode web_readonly。",
                "exit_code": 2,
            }, fmt)
            return 2
        allow_w = [str(x).strip() for x in (getattr(args, "allow_write", None) or []) if str(x).strip()]
        forbid_w = [str(x).strip() for x in (getattr(args, "forbid_write", None) or []) if str(x).strip()]
        if req_role == "web_lead":
            inferred_tests = _infer_test_forbid_patterns(verify_s, target_cwd)
            for pat in inferred_tests:
                if pat not in forbid_w:
                    forbid_w.append(pat)

        baseline_git = _probe_baseline_git(target_cwd)
        model_cands = [x.strip() for x in str(getattr(args, "model", "") or "").split(",") if x.strip()]
        payload: dict[str, Any] = {
            "goal": goal,
            "cwd": str(target_cwd),
            "host_agent": str(getattr(args, "host_agent", "cli") or "cli"),
            "verify_cmd": verify_s,
            "auto_accept_on_pass": bool(getattr(args, "auto_accept_on_pass", False)),
            "role_mode": req_role,
            "allow_write": allow_w,
            "forbid_write": forbid_w,
            "account_id": str(getattr(args, "account", "auto") or "auto"),
            "model_candidates": model_cands,
            "baseline_git": baseline_git,
        }
        if getattr(args, "max_rounds", None) is not None:
            payload["max_rounds"] = int(args.max_rounds)
        if getattr(args, "max_evidence_rounds", None) is not None:
            payload["max_evidence_rounds"] = int(args.max_evidence_rounds)
        ok, res = gw.loop_create(payload)
        if not ok or not isinstance(res, dict):
            err_code = str(res.get("error", "") or "") if isinstance(res, dict) else ""
            err_msg = str(res.get("message") or err_code or res) if isinstance(res, dict) else str(res)
            _cli()._print_result({"ok": False, "error_code": err_code, "error": err_msg, "exit_code": 2}, fmt)
            return 2
        if getattr(args, "step", False):
            new_lp = res.get("loop") or {}
            step_args = argparse.Namespace(
                loop_cmd="step",
                loop_id=str(new_lp.get("loop_id", "")),
                cwd=str(target_cwd),
                host_agent=str(getattr(args, "host_agent", "cli") or "cli"),
                summary=str(getattr(args, "summary", "") or ""),
                summary_file="",
                evidence_file=str(getattr(args, "evidence_file", "") or ""),
                attach=list(getattr(args, "attach", None) or []),
                auto_verify=bool(getattr(args, "auto_verify", False)) or req_role == "web_lead",
                max_wait_sec=getattr(args, "max_wait_sec", None),
                idle_timeout_sec=getattr(args, "idle_timeout_sec", None),
                format=fmt,
            )
            return cmd_loop(step_args)
        view = res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {})
        _cli()._print_result(view, fmt)
        return 0

    target_id = str(getattr(args, "loop_id", "") or "last").strip()
    cwd_hint = str(getattr(args, "cwd", "") or os.getcwd())
    ok_g, res_g = gw.loop_get(target_id, cwd=cwd_hint if target_id.lower() == "last" else "")
    if not ok_g or not isinstance(res_g, dict) or not isinstance(res_g.get("loop"), dict):
        _cli()._print_result({"ok": False, "error": "未找到对应的 Beta 闭环档案", "exit_code": 1}, fmt)
        return 1
    lp = res_g["loop"]
    lid = str(lp.get("loop_id", ""))

    if sub_cmd == "stop":
        ok, res = gw.loop_stop(lid, reason=str(getattr(args, "reason", "user_stopped") or "user_stopped"))
        if not ok or not isinstance(res, dict):
            _cli()._print_result({"ok": False, "error": str(res)}, fmt)
            return 1
        _cli()._print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "resume":
        ok, res = gw.loop_resume(lid)
        if not ok or not isinstance(res, dict):
            _cli()._print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _cli()._print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "sync":
        tid = str(getattr(args, "task_id", "") or lp.get("last_task_id") or "").strip()
        ok, res = gw.loop_sync(lid, task_id=tid)
        if not ok or not isinstance(res, dict):
            _cli()._print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _cli()._print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "record":
        summary = str(getattr(args, "summary", "") or "").strip()
        if getattr(args, "summary_file", ""):
            summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
        err_tail = str(getattr(args, "error_tail", "") or "")
        if getattr(args, "error_file", ""):
            err_tail = Path(args.error_file).read_text(encoding="utf-8", errors="replace").strip()
        files_changed = list(getattr(args, "changed_file", None) or [])
        v_code = getattr(args, "verify_exit_code", None)
        f_cnt = getattr(args, "failed_checks", None)
        scope_viol = ""
        patch_p = ""
        diff_st = ""
        if getattr(args, "run_verify", False):
            run_dir = Path(str(lp.get("worktree_path") or lp.get("cwd") or os.getcwd())).resolve()
            vr = _run_local_verify_and_diff(
                run_dir,
                str(lp.get("verify_cmd", "") or ""),
                lid,
                allow_write=list(lp.get("allow_write") or []),
                forbid_write=list(lp.get("forbid_write") or []),
                base_ref=str((lp.get("baseline_git") or {}).get("head") or "HEAD"),
            )
            v_code = vr["verify_exit_code"]
            f_cnt = vr["failed_checks"]
            if vr["error_tail"] and not err_tail:
                err_tail = vr["error_tail"]
            if vr["files_changed"] and not files_changed:
                files_changed = vr["files_changed"]
            scope_viol = vr["scope_violation"]
            patch_p = vr["patch_path"]
            diff_st = vr["diff_stat"]
            if not summary:
                summary = f"自动验收完成：exit_code={v_code}" + (f"，改动 {len(files_changed)} 个文件" if files_changed else "")
        ok, res = gw.loop_record({
            "loop_id": lid,
            "kind": str(getattr(args, "kind", "round") or "round"),
            "summary": summary,
            "files_changed": files_changed,
            "verify_exit_code": v_code,
            "failed_checks": f_cnt,
            "error_tail": err_tail,
            "local_passed": bool(getattr(args, "local_passed", False)) or (v_code == 0 and not scope_viol),
            "scope_violation": scope_viol,
            "patch_path": patch_p,
            "last_diff_stat": diff_st,
        })
        if not ok or not isinstance(res, dict):
            _cli()._print_result({"ok": False, "error": res.get("error", str(res)) if isinstance(res, dict) else str(res)}, fmt)
            return 1
        _cli()._print_result(res.get("view") or loop_bus.build_compact_loop_view(res.get("loop") or {}), fmt)
        return 0

    if sub_cmd == "step":
        dcfg = cfg.get("delegate") if isinstance(cfg.get("delegate"), dict) else {}
        if not bool(dcfg.get("enabled", False)):
            _cli()._print_result({"ok": False, "error_code": "delegate_disabled", "error": "省额委派总开关已关闭。", "exit_code": 2}, fmt)
            return 2
        if not bool(dcfg.get("beta_loop_enabled", False)):
            _cli()._print_result({"ok": False, "error_code": "beta_loop_disabled", "error": "Beta 双脑闭环开关未开启。", "exit_code": 2}, fmt)
            return 2
        st = str(lp.get("status", "") or "")
        if st in loop_bus.LOOP_TERMINAL_STATES:
            view = loop_bus.build_compact_loop_view(lp)
            view["ok"] = False
            view["error"] = f"闭环已处于终态 ({st})，不可继续 step。"
            _cli()._print_result(view, fmt)
            return 2
        summary = str(getattr(args, "summary", "") or "").strip()
        if getattr(args, "summary_file", ""):
            summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
        ev_file_raw = str(getattr(args, "evidence_file", "") or "").strip()
        ev_text = ""
        if ev_file_raw:
            ev_text = Path(ev_file_raw).read_text(encoding="utf-8", errors="replace").strip()

        # Hard budget guard before dispatching another Web turn (even after resume)
        r_idx_now = int(lp.get("round_index", 0) or 0)
        r_max_now = int(lp.get("max_rounds", 3) or 3)
        final_ev_now = bool(lp.get("pending_final_evidence_turn", False))
        if st == "active" and not final_ev_now and r_idx_now >= r_max_now:
            view = loop_bus.build_compact_loop_view(lp)
            view["ok"] = False
            view["error_code"] = "max_rounds_reached"
            view["error"] = f"已达最大开发轮数上限 ({r_idx_now}/{r_max_now})，已阻止继续下发 Web 请求。"
            _cli()._print_result(view, fmt)
            return 2

        # Auto-account the previous pending Web round when caller jumps straight to `loop step`
        # so `evidence_index` / `round_index` limits and `pending_final_evidence_turn` can never be bypassed.
        rounds_now = list(lp.get("rounds") or [])
        has_pending_round = bool(rounds_now and isinstance(rounds_now[-1], dict) and rounds_now[-1].get("kind") == "pending")
        if st == "waiting_local" or has_pending_round:
            last_v = str(lp.get("last_web_verdict", "") or "").strip().lower()
            pre_kind = "evidence" if (ev_file_raw or last_v == "need_evidence") else "round"
            pre_summary = summary
            if not pre_summary:
                if ev_file_raw:
                    pre_summary = f"回传补充证据（{Path(ev_file_raw).name}，{len(ev_text)} 字符）"
                elif pre_kind == "evidence":
                    pre_summary = "回传补充证据"
                else:
                    pre_summary = "进入下一轮协作"
            ok_pre, res_pre = gw.loop_record({
                "loop_id": lid,
                "kind": pre_kind,
                "summary": pre_summary,
                "local_passed": False,
            })
            if not ok_pre or not isinstance(res_pre, dict):
                _cli()._print_result({"ok": False, "loop_id": lid, "error": f"前置轮次记账失败：{res_pre}", "exit_code": 1}, fmt)
                return 1
            lp = res_pre.get("loop") or lp
            st_after = str(lp.get("status", "") or "")
            if st_after in loop_bus.LOOP_TERMINAL_STATES:
                view = res_pre.get("view") or loop_bus.build_compact_loop_view(lp)
                _cli()._print_result(view, fmt)
                return 0

        role_mode = str(lp.get("role_mode", "web_readonly") or "web_readonly").strip().lower()
        is_lead = role_mode == "web_lead"
        eff_cwd = Path(str(lp.get("worktree_path") or lp.get("cwd") or os.getcwd())).resolve()
        if is_lead and not lp.get("worktree_path"):
            base_ref = str((lp.get("baseline_git") or {}).get("head") or "HEAD")
            try:
                wt_info = _cli().worktree_iso.create_isolated_worktree(eff_cwd, lid, base_ref=base_ref)
                eff_cwd = wt_info.worktree_path
                lp["worktree_path"] = str(wt_info.worktree_path)
                lp["isolation_branch"] = wt_info.branch_name
                gw.loop_update({
                    "loop_id": lid,
                    "action": "set_artifacts",
                    "worktree_path": str(wt_info.worktree_path),
                    "isolation_branch": wt_info.branch_name,
                })
            except Exception as exc:
                _cli()._print_result({
                    "ok": False,
                    "loop_id": lid,
                    "error_code": "worktree_create_failed",
                    "error": f"web_lead 无法创建隔离 worktree：{exc}",
                    "exit_code": 2,
                }, fmt)
                return 2

        web_prompt = _build_loop_web_prompt(lp, summary, ev_text)
        locked_url = str(lp.get("conversation_url", "") or "").strip()
        locked_acc = str(lp.get("account_id", "") or lp.get("requested_account", "auto") or "auto").strip()
        resume_ref = str(lp.get("last_task_id", "") or "").strip() if locked_url else ""

        gw.loop_update({"loop_id": lid, "action": "waiting_web"})
        dl_args = argparse.Namespace(
            task=web_prompt,
            task_file="",
            cwd=str(eff_dir if (eff_dir := eff_cwd) else lp.get("cwd", "") or os.getcwd()),
            host_agent=str(getattr(args, "host_agent", "") or lp.get("host_agent") or "cli"),
            mode="auto",
            account=locked_acc,
            model=",".join(lp.get("model_candidates") or []) if lp.get("model_candidates") else "",
            preset="inherit",
            ui_mode="inherit",
            thinking_level="inherit",
            skill=[],
            attach=list(getattr(args, "attach", None) or []),
            attach_any=False,
            context_file=[],
            isolate=False,
            base_ref="HEAD",
            export_patch_only=False,
            allow_write=list(lp.get("allow_write") or []) if is_lead else [],
            forbid_write=list(lp.get("forbid_write") or []) if is_lead else ["**"],
            verify="",
            output_dir="",
            filename="",
            aspect="",
            style="",
            no_text=False,
            no_manifest=True,
            loop_id=lid,
            loop_readonly=(not is_lead),
            detach=False,
            max_wait_sec=getattr(args, "max_wait_sec", None),
            idle_timeout_sec=getattr(args, "idle_timeout_sec", None),
            resume=resume_ref,
            resume_url="",
            format="json",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _cli().cmd_delegate(dl_args)
        raw_out = buf.getvalue().strip()
        dl_res: dict[str, Any] = {}
        try:
            parsed = json.loads(raw_out) if raw_out else {}
            if isinstance(parsed, dict):
                dl_res = parsed
        except Exception:
            dl_res = {}
        tid = str(dl_res.get("task_id") or "").strip()
        if rc in (4, 15):
            gw.loop_update({
                "loop_id": lid,
                "action": "needs_human",
                "task_id": tid,
                "reason": str(dl_res.get("error") or f"delegate returned exit_code={rc}"),
            })
            _, g2 = gw.loop_get(lid)
            view = (g2.get("view") if isinstance(g2, dict) else None) or {"ok": False, "loop_id": lid, "status": "halted_needs_human"}
            view["exit_code"] = rc
            _cli()._print_result(view, fmt)
            return rc
        if rc != 0:
            if tid:
                try:
                    gw.loop_update({"loop_id": lid, "action": "waiting_web", "task_id": tid})
                except Exception:
                    pass
            err_m = str(dl_res.get("error") or f"delegate failed (rc={rc})")
            _cli()._print_result({
                "ok": False,
                "loop_id": lid,
                "task_id": tid,
                "exit_code": rc,
                "error": err_m,
                "hint": f"若网页已生成回答，可执行 `wincontrol harvest {tid}` 后再 `wincontrol loop sync {lid}` 零额度续接。" if tid else "",
            }, fmt)
            return rc

        ok_s, res_s = gw.loop_sync(lid, task_id=tid)
        if not ok_s or not isinstance(res_s, dict):
            _cli()._print_result({"ok": False, "loop_id": lid, "task_id": tid, "error": str(res_s)}, fmt)
            return 1
        do_auto_verify = bool(getattr(args, "auto_verify", False)) or is_lead
        if do_auto_verify and str(lp.get("verify_cmd", "") or "").strip():
            synced_lp = res_s.get("loop") or lp
            if str(synced_lp.get("status", "")) not in loop_bus.LOOP_TERMINAL_STATES:
                run_dir = Path(str(synced_lp.get("worktree_path") or eff_cwd)).resolve()
                vr = _run_local_verify_and_diff(
                    run_dir,
                    str(synced_lp.get("verify_cmd", "") or ""),
                    lid,
                    allow_write=list(synced_lp.get("allow_write") or []),
                    forbid_write=list(synced_lp.get("forbid_write") or []),
                    base_ref=str((synced_lp.get("baseline_git") or {}).get("head") or "HEAD"),
                )
                ok_rec, res_rec = gw.loop_record({
                    "loop_id": lid,
                    "kind": "round",
                    "summary": (
                        f"本地独立验收：exit_code={vr['verify_exit_code']}"
                        + (f"，改动 {len(vr['files_changed'])} 个文件" if vr["files_changed"] else "，无文件改动")
                    ),
                    "files_changed": vr["files_changed"],
                    "verify_exit_code": vr["verify_exit_code"],
                    "failed_checks": vr["failed_checks"],
                    "error_tail": vr["error_tail"],
                    "local_passed": (vr["verify_exit_code"] == 0 and not vr["scope_violation"]),
                    "scope_violation": vr["scope_violation"],
                    "patch_path": vr["patch_path"],
                    "last_diff_stat": vr["diff_stat"],
                })
                if ok_rec and isinstance(res_rec, dict):
                    view = res_rec.get("view") or loop_bus.build_compact_loop_view(res_rec.get("loop") or {})
                    _cli()._print_result(view, fmt)
                    return 0
        view = res_s.get("view") or loop_bus.build_compact_loop_view(res_s.get("loop") or {})
        _cli()._print_result(view, fmt)
        return 0

    _cli()._print_result({"ok": False, "error": f"未知 loop 子命令: {sub_cmd}", "exit_code": 2}, fmt)
    return 2
