---
name: watch
description: Design and run safe, bounded, self-terminating monitoring and conditional task relays for long-running jobs, CI runs, or services. Use when the user says "/watch", "/schedule", "用 watch 模式", "定时监控", "定时巡检", "盯紧这个长任务", or "跑完自动接力下一个".
---
# watch

Safe, bounded monitoring and conditional relay mode with explicit exit gates, cutoff caps, and idempotency guards.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Verify Real Scheduling Capability Honestly
- **If native recurring/one-off scheduling tools exist in this session**:
  - Check existing schedules first to prevent duplicates, then create a bounded schedule with a self-contained trigger prompt embedding all IDs, paths, safety red lines, idempotency checks, and auto-completion exit criteria.
- **If NO native scheduling tools exist (e.g., standard interactive Chat)**:
  - **Be 100% honest immediately**: Do NOT pretend a background timer or autonomous wake-up has been scheduled.
  - Clearly explain the boundary, help lock the 5-field Monitor Contract below, and offer the real options (switch to a scheduled-action mode if available, or use connected host tooling if available).

### 2. Lock the 5-Field Monitor Contract
1. **Target**: Exact job ID, endpoint/URL, log path, or CI/PR identifier.
2. **Cadence & Hard Cutoff**: Check interval + absolute end time or max iteration cap (never infinite).
3. **Action Policy**: Normal (concise status only), Anomaly (alert-only by default, or strictly whitelisted safe action), Optional Relay (mandatory pre-flight idempotency check so follow-up jobs never duplicate).
4. **Hard Safety Guardrails**: Explicit forbidden mutations (`no unauthorized push/delete/paid compute`).
5. **Auto-Completion Exit Gate**: Concrete verifiable evidence required to mark the monitor complete and stop.

### 3. Confirm Cleanly
- Summarize target, cadence/cutoff, active guardrails, and exact stop criteria.

## Gotchas
- Never create an open-ended monitor without a hard cutoff and exit gate.
- Never omit idempotency checks in conditional relay logic.
- Never claim a background schedule is active when the current session lacks scheduling tools.
