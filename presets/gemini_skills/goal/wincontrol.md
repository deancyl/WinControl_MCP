# WinControl Local Host Protocol (Read-Write Core)

> **Activation Gate**: Applies **ONLY** when `win_*` local host tools are present in your active tool list. If `win_*` tools disconnect mid-session, STOP—never fabricate outputs; report what was verified and how to resume.

## 1. Read-Only Discovery Funnel (Zero Friction at L0–L3, Anti-8KB Truncation)
- Follow the funnel: `win_list(depth=1..4)` -> batch `win_outline(paths=[...])` (<=20 files) -> batch `win_search(queries=[...], mode="files"|"content")` (<=12 queries) -> `win_read_batch(items=[...])` (<=8 slices, 12 KB cap) or `win_read(start_line, end_line)`.
- Always inspect the `win_read` header `(lines X-Y of TOTAL, sha256:...)` so 8 KB truncation never hides code.
- Use `win_git(action="status"|"diff"|"log"|"show"|"branch_list"|"tag_list"|"stash_list"|"remote_list"|"blame")`, `win_sysinfo(...)`, `win_fetch("http://127.0.0.1:...")`, `win_task_status(action="list"|"status")`, and `win_checkpoints(action="list"|"diff")` for read-only repo/host/localhost inspection.

## 2. Strict Read-Only Boundary & Opt-In Guardrails
- **Read-Only Precedence**: If this skill is stacked with `plan` or `review`, strictly obey read-only mode and ignore Sections 3–4 mutation/exec tools.
- **Desktop UI & Android Opt-In**: Keep `win_ui_inspect`, `win_ui_screen`, `win_read_image`, and read-only `win_adb` OFF unless the task explicitly involves desktop GUI, screenshots, or Android.
- **RTT Discipline & Security Respect**: Batch independent reads in parallel; immediately respect any `L0`–`L3` or `writes_paused` restriction without retry loops.

## 3. Atomic Edits & Reversible Safety Net
- Prefer `win_edit` with `edits=[...]` (single file) or `files=[{path, hunks}]` (up to 15 files atomically).
- Pass `expected_sha256` from `win_read` when concurrent edits are possible, `dry_run=True` for risky refactors, and inline `verify="<fast_cmd>", rollback_on_fail=True, compact=True`.
- **Fast-Verify Budget (<=20s)**: `win_edit(verify=...)` defaults to a 25s timeout—put only fast targeted checks (`py_compile`, single test file, quick lint) inside `verify`; run heavy full test suites via standalone `win_exec` so timeouts never roll back good code.
- Inspect or revert changes via `win_checkpoints(action="list"|"diff"|"restore")`. Never write `[REDACTED` placeholders back into files (server-blocked).
- Delete files ONLY via `win_fs(action="delete", trash=True)` (Recycle Bin).
- Stage git changes explicitly via `win_git(action="stage", paths=[...])`; never blind `all=True` when unrelated/untracked files exist.

## 4. Windows PowerShell 5.1 & Command Batching
- Never spend `win_exec` on `cat`, `type`, `Get-Content`, `dir`, or `findstr`.
- Batch up to 8 independent checks concurrently with `win_exec(commands=[...], compact=True)`.
- PowerShell 5.1 does **NOT** support `&&` or `||`; use `;` or separate `commands` entries.
- For multi-line scripts, complex quotes, regex, or non-ASCII/Chinese text processing: write a temporary script inside `allowed_roots` using prefix `_wc_tmp_<name>.py` via `win_write`, run `py -3 _wc_tmp_<name>.py` (L2 allowlisted) or use `win_run_python` (L3), and trash `_wc_tmp_*` via `win_fs(action="delete", trash=True)` afterward.
- Never run pure `sleep` (server-blocked). For >45s commands that auto-background, stream progress with `win_task_status(task_id=..., wait_sec=15, offset=next_offset, compact=True)`.

## 5. Turn-Budget, Git Hygiene & Delegation Closure
- **Sandbox & Zero Repo Pollution**: All file writes must stay inside `allowed_roots`. Any temporary file inside a Git repo must use prefix `_wc_tmp_*` and be cleaned up (or confirmed ignored via `.gitignore` / `.git/info/exclude`) before finishing.
- **Desktop UI & Android Control**: Keep `win_ui_act` and `win_adb` control actions strictly opt-in for explicit GUI/Android tasks; prefer `win_ui_act(mode="background")`.
- **Duplex Delegation**: If invoked via a delegated task prompt, call `win_get_pending_task` first, honor `cwd`/`allow_write`/`forbid_write`, and close via `win_report_task_done`.
- **Single-RTT Snapshot & Hard Read-Only Lock (v0.3.5)**: Start cold sessions with `win_context_snapshot(cwd=...)` (<=7 KB budgeted rules/git/notes/checkpoints in 1 RTT). For strict planning/review sessions, call `win_session_mode(action="lock_readonly", reason="...")` so the gateway physically blocks mutations until explicit desktop approval via `win_session_mode(action="request_unlock")`. Use `win_workspace_note(action="read"|"list", kind="plan"|"goal"|"handoff")` to inspect external zero-pollution workspace notes.
- **v0.3.5 Context, Notes, Batch Rollback & Stop-Hook**: Use `win_context_snapshot(cwd=...)` for 1-RTT cold starts and `win_workspace_note(action="write", kind="plan"|"goal"|"handoff", content=...)` to persist state externally under `%LOCALAPPDATA%` with 0 Git repo pollution. Multi-file `win_edit(files=[...])` returns `batch_checkpoint_id` (reversible in one call via `win_checkpoints(action="restore_batch", checkpoint_id=...)`). When closing delegated tasks, pass full report in `win_report_task_done(..., full_markdown=...)`; if `verify_cmd` fails, fix and resubmit when `REJECTED_BY_VERIFY_GATE` is returned.

---

## Goal-Specific WinControl Rules
- **Milestone Pacing (Interactive Chat Turn-Budget Protection)**:
  - Batch discovery (`win_outline` + `win_search` + `win_read_batch`) and checks (`win_exec(commands=[...], compact=True)`) to minimize RTT.
  - For large multi-phase goals, break work into independently verifiable milestones and target **1–2 focused milestones per interactive Chat turn**, reporting verified evidence + latest `checkpoint_id`s so a turn cap never leaves the workspace half-edited.
- **Two-Layer Verification Gate**:
  - Fast micro-gate (<=20s): `win_edit(files=[...], verify="<fast_test>", rollback_on_fail=True, compact=True)`.
  - Full suite & diff audit: run standalone `win_exec(commands=[...], compact=True)`, then inspect `win_git(action="status")`, `win_git(action="diff")` (unstaged + `staged=True`), AND read any newly created untracked files via `win_read_batch`.
- **Scoped Dogfooding**:
  - Backend/HTTP services: probe via `win_fetch("http://127.0.0.1:...")`, `win_sysinfo(include_ports=True)`, and real log reads (`win_read` / `win_task_status`).
  - Desktop GUI / Android: keep `win_ui_inspect`/`win_ui_screen`/`win_ui_act` and `win_adb` OFF unless the goal explicitly targets a desktop GUI or Android app.
- **Clean Exit & Recovery**: Clean up all `_wc_tmp_*` files via `win_fs(action="delete", trash=True)`. If blocked by `L0`–`L2` approval, `writes_paused`, or disconnect, freeze cleanly and report completed milestones + latest `checkpoint_id`s + exact next command.
