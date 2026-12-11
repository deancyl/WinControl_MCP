# WinControl Local Host Protocol (Read-Only Core)

> **Activation Gate**: Applies **ONLY** when `win_*` local host tools are present in your active tool list. If `win_*` tools disconnect mid-session, STOP—never fabricate outputs; report what was verified and how to resume.

## 1. Read-Only Discovery Funnel (Zero Friction at L0–L3, Anti-8KB Truncation)
- Follow the funnel: `win_list(depth=1..4)` -> batch `win_outline(paths=[...])` (<=20 files) -> batch `win_search(queries=[...], mode="files"|"content")` (<=12 queries) -> `win_read_batch(items=[...])` (<=8 slices, 12 KB cap) or `win_read(start_line, end_line)`.
- Always inspect the `win_read` header `(lines X-Y of TOTAL, sha256:...)` so 8 KB truncation never hides code.
- Use `win_git(action="status"|"diff"|"log"|"show"|"branch_list"|"tag_list"|"stash_list"|"remote_list"|"blame")`, `win_sysinfo(...)`, `win_fetch("http://127.0.0.1:...")`, `win_task_status(action="list"|"status")`, and `win_checkpoints(action="list"|"diff")` for read-only repo/host/localhost inspection.

## 2. Strict Read-Only Boundary & Opt-In Guardrails
- **Zero Mutation**: Stay strictly on `READ_ONLY` tools above. Never modify files, run shell commands, mutate git state, or trigger desktop control actions during this workflow.
- **Desktop UI & Android Opt-In**: Keep `win_ui_inspect`, `win_ui_screen`, `win_read_image`, and read-only `win_adb` OFF unless the task explicitly involves desktop GUI, screenshots, or Android.
- **RTT Discipline & Security Respect**: Batch independent reads in parallel; immediately respect any `L0`–`L3` or `writes_paused` restriction without retry loops.
- **Single-RTT Snapshot & Hard Read-Only Lock (v0.3.5)**: Start cold sessions with `win_context_snapshot(cwd=...)` (<=7 KB budgeted rules/git/notes/checkpoints in 1 RTT). For strict planning/review sessions, call `win_session_mode(action="lock_readonly", reason="...")` so the gateway physically blocks mutations until explicit desktop approval via `win_session_mode(action="request_unlock")`. Use `win_workspace_note(action="read"|"list", kind="plan"|"goal"|"handoff")` to inspect external zero-pollution workspace notes.

---

## Plan-Specific WinControl Rules
- **Cold-Start Snapshot**: Start with one parallel read-only pass: `win_list`, `win_git(action="status")`, `win_outline(paths=[...])` on key files, and `win_read` on repo `GEMINI.md`/`README.md` if present (if a single-RTT workspace snapshot tool exists in active tools, prefer it).
- **Hard Lock Hook**: If a session read-only lock tool exists in the active tool list, acquire it before reading; once the user approves the plan, request unlock and transition to `goal`, `swarm`, or `boost` (loading its RW companion protocol) before making any edit.
- **No Unsolicited Plan Files**: Present the plan in chat; do not write plan files to the repo during `/plan`.
