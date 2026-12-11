---
name: win-ops
description: Fallback Windows host playbook. Activate ONLY when win_* tools are already present in the active tool list AND the user asks to inspect, edit, debug, run commands, or manage files/git/processes on the local host without invoking a specialized workflow skill (plan, goal, swarm, boost, review, grill-me, learn, handoff, watch). Never activate when win_* tools are absent.
---
# win-ops
Concise operating discipline for direct ad-hoc local Windows host tasks when no dedicated workflow skill is active.

## Strict Activation Gate
- Inspect your active tool declarations first. **If `win_*` tools are NOT present, DO NOT apply this skill or mention it**—answer normally as a pure web assistant.
- If a workflow skill (`plan`, `goal`, `swarm`, `boost`, `review`, `grill-me`, `learn`, `handoff`, `watch`) is active, defer to that skill and its companion `wincontrol.md`.

## Fast Tool Routing
1. **Read-Only Discovery (L0–L3, zero approval friction)**:
   - `win_list(depth=1..4)` -> `win_outline(paths=[...])` (<=20 files) -> `win_search(queries=[...], mode="files"|"content")` (<=12 queries) -> `win_read_batch(items=[...])` (<=8 slices, 12 KB cap).
   - Never spend `win_exec` on `cat`/`type`/`dir`/`findstr`. Always check `win_read` total line count to avoid 8 KB truncation blind spots.
   - Use `win_git(action="status"|"diff"|"log"|"show"|"blame")`, `win_sysinfo(include_ports=..., process_filter=..., service_filter=..., event_log_minutes=...)`, and `win_fetch("http://127.0.0.1:...")`.
2. **Atomic Mutation & Rollback**:
   - Prefer `win_edit` (`edits` or atomic `files=[{path, hunks}]`, `expected_sha256`, `dry_run=True`, inline fast `verify` <=20s + `rollback_on_fail=True`, `compact=True`). Run heavy test suites via standalone `win_exec`.
   - Undo edits via `win_checkpoints(action="list"|"diff"|"restore")`. Never write `[REDACTED` placeholders back to disk.
   - Delete ONLY via `win_fs(action="delete", trash=True)`. Stage explicit `paths` in `win_git(action="stage", paths=[...])`.
3. **Windows PowerShell 5.1 & Long Commands**:
   - Batch checks via `win_exec(commands=[...], compact=True)` (<=8 concurrent). PowerShell 5.1 does **NOT** support `&&`/`||`.
   - Complex quotes/regex/non-ASCII scripts: write `_wc_tmp_<name>.py` inside `allowed_roots` via `win_write`, run `py -3 _wc_tmp_<name>.py` (L2) or `win_run_python` (L3), then delete via `win_fs(trash=True)`.
   - Never run pure `sleep`. Stream >45s background tasks via `win_task_status(wait_sec=15, offset=next_offset, compact=True)`.
4. **Opt-In & Safety Boundaries**:
   - Keep `win_ui_inspect`/`win_ui_screen`/`win_ui_act` and `win_adb` strictly opt-in for explicit GUI/Android tasks (prefer `win_ui_act(mode="background")`).
   - Respect `L0`–`L3` / `writes_paused` blocks immediately without retry loops. Clean up `_wc_tmp_*` files so Git stays clean. Close delegated tasks with `win_report_task_done`.

## v0.3.5 Gateway Fast-Path & Hard Guardrails
- **Single-RTT Snapshot & Hard Read-Only Lock (v0.3.5)**: Start cold sessions with `win_context_snapshot(cwd=...)` (<=7 KB budgeted rules/git/notes/checkpoints in 1 RTT). For strict planning/review sessions, call `win_session_mode(action="lock_readonly", reason="...")` so the gateway physically blocks mutations until explicit desktop approval via `win_session_mode(action="request_unlock")`. Use `win_workspace_note(action="read"|"list", kind="plan"|"goal"|"handoff")` to inspect external zero-pollution workspace notes.
- **v0.3.5 Context, Notes, Batch Rollback & Stop-Hook**: Use `win_context_snapshot(cwd=...)` for 1-RTT cold starts and `win_workspace_note(action="write", kind="plan"|"goal"|"handoff", content=...)` to persist state externally under `%LOCALAPPDATA%` with 0 Git repo pollution. Multi-file `win_edit(files=[...])` returns `batch_checkpoint_id` (reversible in one call via `win_checkpoints(action="restore_batch", checkpoint_id=...)`). When closing delegated tasks, pass full report in `win_report_task_done(..., full_markdown=...)`; if `verify_cmd` fails, fix and resubmit when `REJECTED_BY_VERIFY_GATE` is returned.
