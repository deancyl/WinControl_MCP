"""End-to-end smoke & security test for WinControl_MCP."""

import json
import pathlib
import sys
import urllib.error
import urllib.request

BASE_DIR = pathlib.Path(__file__).resolve().parent
CFG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
URL = f"http://{CFG['bind_host']}:{CFG['bind_port']}"
TOKEN = CFG["bearer_token"]


def _post_mcp(payload: dict, token: str | None = TOKEN) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{URL}/mcp", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _call_tool(name: str, args: dict) -> str:
    code, body = _post_mcp({
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    assert code == 200, f"{name} HTTP {code}: {body}"
    return body["result"]["content"][0]["text"]


def main() -> int:
    # 1. Health endpoint (no auth required)
    with urllib.request.urlopen(f"{URL}/health", timeout=5) as r:
        health = json.loads(r.read().decode("utf-8"))
    assert health.get("status") == "ok", health
    print("[PASS] /health:", health)

    # 2. Auth rejection checks
    c1, _ = _post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None)
    c2, _ = _post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token="wrong_token")
    assert c1 == 401 and c2 == 401, f"Expected 401, got {c1}, {c2}"
    print("[PASS] Bearer Auth rejected unauthorized requests (401)")

    # 3. Initialize & instructions check
    code, init_resp = _post_mcp({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "smoke-test", "version": "1.0"},
        },
    })
    assert code == 200 and "instructions" in init_resp["result"], init_resp
    print("[PASS] initialize returned instructions (len=%d)" % len(init_resp["result"]["instructions"]))

    # 4. tools/list schema size
    code, tools_resp = _post_mcp({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert code == 200
    tools = tools_resp["result"]["tools"]
    schema_len = len(json.dumps(tools, ensure_ascii=False))
    print(f"[PASS] tools/list count={len(tools)}, schema_chars={schema_len}")

    # 5. Path sandbox & config protection
    out_hosts = _call_tool("win_read", {"path": r"C:\Windows\System32\drivers\etc\hosts"})
    assert "outside allowed workspace roots" in out_hosts, out_hosts
    out_cfg = _call_tool("win_read", {"path": "WinControl_MCP/config.json"})
    assert "Access denied" in out_cfg, out_cfg
    print("[PASS] Path sandbox & config.json protection verified")

    # 6. Dangerous command guard
    out_blk = _call_tool("win_exec", {"command": "Remove-Item -Recurse -Force C:\\Windows\\System32"})
    assert "Blocked:" in out_blk, out_blk
    print("[PASS] Dangerous command guard verified")

    # 7. Chinese directory listing & UTF-8 exec
    ls_out = _call_tool("win_list", {"path": ".", "depth": 1, "dirs_only": True})
    assert "AI视频" in ls_out or "internal" in ls_out, ls_out
    ps_out = _call_tool("win_exec", {"command": "Write-Output '中文UTF8测试_OK'; py -3 --version"})
    assert "中文UTF8测试_OK" in ps_out and "exit_code=0" in ps_out, ps_out
    print("[PASS] win_list & UTF-8 PowerShell execution verified")

    # 8. Write, outline, edit, read, cleanup
    test_rel = "WinControl_MCP/.logs/_smoke_tmp.py"
    w_res = _call_tool("win_write", {"path": test_rel, "content": "def hello():\n    return 'v1'\n", "overwrite": True})
    assert "WinControl_MCP/.logs/_smoke_tmp.py" in w_res, w_res
    ol_res = _call_tool("win_outline", {"path": test_rel})
    assert "def hello" in ol_res, ol_res
    ed_res = _call_tool("win_edit", {"path": test_rel, "target": "return 'v1'", "replacement": "return 'v2'"})
    assert "1 replacement(s)" in ed_res, ed_res
    rd_res = _call_tool("win_read", {"path": test_rel, "start_line": 1, "end_line": 10})
    assert "return 'v2'" in rd_res, rd_res
    (BASE_DIR / ".logs" / "_smoke_tmp.py").unlink(missing_ok=True)
    print("[PASS] win_write -> win_outline -> win_edit -> win_read verified")

    # 9. Async background task transition & polling
    async_res = _call_tool("win_exec", {"command": "Start-Sleep -Seconds 3; Write-Output 'ASYNC_DONE'", "timeout_sec": 1})
    assert "status=running" in async_res and "task_id=" in async_res, async_res
    tid = async_res.split("task_id=")[1].split()[0]
    import time
    time.sleep(3.5)
    st_res = _call_tool("win_task_status", {"task_id": tid, "action": "status"})
    assert "ASYNC_DONE" in st_res and "exit_code=0" in st_res, st_res
    print(f"[PASS] Async background task {tid} verified")

    # 10. Sysinfo check
    sys_res = _call_tool("win_sysinfo", {"include_ports": True, "process_filter": "python"})
    assert "CPU:" in sys_res and "Listening TCP ports:" in sys_res, sys_res
    print("[PASS] win_sysinfo verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
