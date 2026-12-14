"""WinControl_MCP v0.3.0 — Repository-External Git Worktree Isolation.

Creates clean external `git worktree` checkouts under `%LOCALAPPDATA%\\WinControl_MCP\\worktrees\\`
so delegated coding tasks never pollute the host agent's main workspace `git status`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _run_git(args: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    return proc.returncode, proc.stdout, proc.stderr


def default_worktree_base() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(local_app) / "WinControl_MCP" / "worktrees"


@dataclass
class WorktreeInfo:
    repo_root: Path
    worktree_path: Path
    branch_name: str
    base_ref: str


def detect_git_root(path: str | Path) -> Path | None:
    p = Path(path).resolve()
    if not p.exists():
        return None
    rc, out, _ = _run_git(["rev-parse", "--show-toplevel"], p)
    if rc != 0 or not out.strip():
        return None
    return Path(out.strip()).resolve()


def create_isolated_worktree(
    repo_dir: str | Path,
    task_id: str,
    *,
    base_ref: str = "HEAD",
    base_dir: Path | None = None,
) -> WorktreeInfo:
    """Create a repository-external git worktree on branch `wincontrol/<task_id>`."""
    git_root = detect_git_root(repo_dir)
    if not git_root:
        raise RuntimeError(f"目录不是有效的 Git 仓库，无法启用 --isolate: {repo_dir}")

    wt_root = (base_dir or default_worktree_base()).resolve()
    try:
        wt_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"无法创建隔离 worktree 根目录 {wt_root}（可能是宿主沙箱对 %LOCALAPPDATA% 只读；只读审查任务请勿加 --isolate）: {exc}"
        ) from exc
    wt_path = wt_root / task_id
    branch_name = f"wincontrol/{task_id}"

    # Prune stale worktree metadata and clean any orphan dir/branch from an aborted run with the same task_id
    _run_git(["worktree", "prune"], git_root)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    rc_ref, _, _ = _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], git_root)
    branch_existed_before = rc_ref == 0
    if branch_existed_before:
        _run_git(["branch", "-D", branch_name], git_root)

    rc_base, base_sha_out, _ = _run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], git_root)
    resolved_base_ref = base_sha_out.strip() if rc_base == 0 and base_sha_out.strip() else base_ref

    rc, _, err = _run_git(["worktree", "add", "-b", branch_name, str(wt_path), resolved_base_ref], git_root)
    if rc != 0:
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
        _run_git(["worktree", "prune"], git_root)
        _run_git(["branch", "-D", branch_name], git_root)
        err_s = err.strip()
        low_err = err_s.lower()
        if any(k in low_err for k in ("permission denied", "access is denied", "read-only", "cannot create")):
            raise RuntimeError(
                f"创建隔离 worktree 失败（疑似沙箱目录权限受限，只读任务请勿传 --isolate）: {err_s}"
            )
        raise RuntimeError(f"创建隔离 worktree 失败: {err_s}")

    return WorktreeInfo(
        repo_root=git_root,
        worktree_path=wt_path,
        branch_name=branch_name,
        base_ref=resolved_base_ref,
    )


def _export_diff_patch(wt_path: Path, patch_file: Path) -> bool:
    """Stage untracked files via intent-to-add and export unified diff to patch_file."""
    _run_git(["add", "-N", "."], wt_path)
    rc, out, _ = _run_git(["diff", "HEAD"], wt_path)
    if rc == 0 and out.strip():
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        patch_file.write_text(out, encoding="utf-8")
        return True
    return False


def _remove_worktree(repo_root: Path, wt_path: Path, branch_name: str = "", *, delete_branch: bool = False) -> None:
    _run_git(["worktree", "remove", "--force", str(wt_path)], repo_root)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    _run_git(["worktree", "prune"], repo_root)
    if delete_branch and branch_name:
        _run_git(["branch", "-D", branch_name], repo_root)


def finalize_worktree(
    info: WorktreeInfo,
    *,
    task_id: str,
    commit_message: str = "",
    export_patch_only: bool = False,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """Commit or export patch from isolated worktree and clean up working directory."""
    result: dict[str, Any] = {
        "isolation_branch": "",
        "commit_sha": "",
        "diff_stat": "",
        "cherry_pick_cmd": "",
        "patch_path": "",
        "has_changes": False,
    }

    rc_st, st_out, _ = _run_git(["status", "--porcelain"], info.worktree_path)
    has_uncommitted = rc_st == 0 and bool(st_out.strip())

    # Check if Gemini already committed inside the worktree
    rc_cnt, cnt_out, _ = _run_git(["rev-list", "--count", f"{info.base_ref}..HEAD"], info.worktree_path)
    ahead_commits = int(cnt_out.strip()) if rc_cnt == 0 and cnt_out.strip().isdigit() else 0

    if not has_uncommitted and ahead_commits == 0:
        _remove_worktree(info.repo_root, info.worktree_path, info.branch_name, delete_branch=True)
        return result

    result["has_changes"] = True

    if export_patch_only:
        patch_dir = reports_dir or (info.repo_root / ".runtime" / "reports")
        patch_file = patch_dir / f"{task_id}.patch"
        if has_uncommitted:
            _export_diff_patch(info.worktree_path, patch_file)
        else:
            rc_d, d_out, _ = _run_git(["diff", f"{info.base_ref}..HEAD"], info.worktree_path)
            if rc_d == 0 and d_out.strip():
                patch_file.parent.mkdir(parents=True, exist_ok=True)
                patch_file.write_text(d_out, encoding="utf-8")
        if patch_file.exists():
            result["patch_path"] = str(patch_file)
        _remove_worktree(info.repo_root, info.worktree_path, info.branch_name, delete_branch=True)
        return result

    if has_uncommitted:
        _run_git(["add", "-A"], info.worktree_path)
        msg = commit_message or f"wincontrol delegate {task_id}"
        rc_c, _, err_c = _run_git(
            [
                "-c",
                "user.name=WinControl Delegate",
                "-c",
                "user.email=delegate@wincontrol.local",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--no-verify",
                "-m",
                msg,
            ],
            info.worktree_path,
        )
        if rc_c != 0:
            # Fallback to exporting patch if commit failed
            patch_dir = reports_dir or (info.repo_root / ".runtime" / "reports")
            patch_file = patch_dir / f"{task_id}.patch"
            if _export_diff_patch(info.worktree_path, patch_file):
                result["patch_path"] = str(patch_file)
            _remove_worktree(info.repo_root, info.worktree_path, info.branch_name, delete_branch=True)
            return result

    rc_sha, sha_out, _ = _run_git(["rev-parse", "--short", "HEAD"], info.worktree_path)
    rc_stat, stat_out, _ = _run_git(["diff", "--stat", f"{info.base_ref}..HEAD"], info.worktree_path)
    sha = sha_out.strip() if rc_sha == 0 else ""

    result["isolation_branch"] = info.branch_name
    result["commit_sha"] = sha
    result["diff_stat"] = stat_out.strip() if rc_stat == 0 else ""
    if sha:
        result["cherry_pick_cmd"] = f"git cherry-pick {sha}"

    # Remove worktree directory, keeping the branch in repo_root for cherry-pick
    _remove_worktree(info.repo_root, info.worktree_path, info.branch_name, delete_branch=False)
    return result


def is_worktree_clean(info: WorktreeInfo) -> bool:
    """Return True if the isolated worktree has neither uncommitted changes nor commits ahead of base_ref."""
    if not info.worktree_path.exists():
        return True
    rc_st, st_out, _ = _run_git(["status", "--porcelain"], info.worktree_path)
    if rc_st == 0 and st_out.strip():
        return False
    rc_cnt, cnt_out, _ = _run_git(["rev-list", "--count", f"{info.base_ref}..HEAD"], info.worktree_path)
    if rc_cnt == 0 and cnt_out.strip().isdigit() and int(cnt_out.strip()) > 0:
        return False
    return True


def abort_and_preserve_patch(info: WorktreeInfo, task_id: str, reports_dir: Path) -> str:
    """On failure, save any partial diff (uncommitted or committed ahead of base_ref) as a `.patch` file and cleanly delete worktree & branch."""
    patch_file = reports_dir / f"{task_id}.patch"
    saved = ""
    if info.worktree_path.exists():
        if _export_diff_patch(info.worktree_path, patch_file):
            saved = str(patch_file)
        else:
            rc_d, d_out, _ = _run_git(["diff", f"{info.base_ref}..HEAD"], info.worktree_path)
            if rc_d == 0 and d_out.strip():
                patch_file.parent.mkdir(parents=True, exist_ok=True)
                patch_file.write_text(d_out, encoding="utf-8")
                saved = str(patch_file)
    _remove_worktree(info.repo_root, info.worktree_path, info.branch_name, delete_branch=True)
    return saved
