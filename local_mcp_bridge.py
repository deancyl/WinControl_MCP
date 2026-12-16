"""WinControl_MCP v0.3.0 — Optional Lightweight Local Stdio MCP Bridge.

Exposes only 3 minimal tools (`wincontrol_delegate_start`, `wincontrol_delegate_wait`,
`wincontrol_delegate_status`) over Stdio MCP for GUI clients (Claude Desktop / Cursor / etc.)
that prefer MCP tools over CLI rules, while avoiding 180s MCP transport timeouts.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

BASE_DIR = Path(__file__).resolve().parent
CLI_PATH = BASE_DIR / "delegate_cli.py"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

mcp = MCPServer("WinControl-Local-Delegate")


def _run_cli(args: list[str], timeout: int = 130) -> str:
    proc = subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if out:
        return out
    return json.dumps({"ok": proc.returncode == 0, "exit_code": proc.returncode, "stderr": err}, ensure_ascii=False)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def wincontrol_delegate_start(
    task: str,
    cwd: str = "",
    mode: str = "auto",
    account: str = "auto",
    model: str = "",
    isolate: bool = False,
    allow_write: list[str] | None = None,
    forbid_write: list[str] | None = None,
    attach: list[str] | None = None,
    verify: str = "",
    output_dir: str = "",
    filename: str = "",
    aspect: str = "",
) -> str:
    """Start a delegated Gemini Web task in detached mode (returns task_id immediately without risking MCP timeout)."""
    cmd = ["delegate", "--detach", "--format", "json", "--host-agent", "mcp_bridge", "--task", task, "--mode", mode, "--account", account]
    if cwd:
        cmd.extend(["--cwd", cwd])
    if model:
        cmd.extend(["--model", model])
    if isolate:
        cmd.append("--isolate")
    for g in (allow_write or []):
        cmd.extend(["--allow-write", g])
    for g in (forbid_write or []):
        cmd.extend(["--forbid-write", g])
    for f in (attach or []):
        cmd.extend(["--attach", f])
    if verify:
        cmd.extend(["--verify", verify])
    if output_dir:
        cmd.extend(["--output-dir", output_dir])
    if filename:
        cmd.extend(["--filename", filename])
    if aspect:
        cmd.extend(["--aspect", aspect])
    return _run_cli(cmd, timeout=20)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def wincontrol_delegate_wait(task_id: str, max_wait_sec: int = 120) -> str:
    """Wait for a delegated task (bounded to <=120s per call to stay safely under 180s MCP timeouts) and return compact JSON report."""
    bounded = max(5, min(int(max_wait_sec or 120), 120))
    return _run_cli(["wait", task_id, "--max-wait-sec", str(bounded), "--format", "json"], timeout=bounded + 10)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
def wincontrol_delegate_status() -> str:
    """List delegated task queue, active human-intervention events, and global model/account cooldowns."""
    return _run_cli(["status", "--format", "json"], timeout=15)


if __name__ == "__main__":
    mcp.run(transport="stdio")
