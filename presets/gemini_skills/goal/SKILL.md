---
name: goal
description: Execute multi-step objectives autonomously until every acceptance criterion passes with verified evidence. Use when the user says "/goal", "用 goal 模式", "自主完成", "端到端完成", "一直做到验收通过", "不要中途停", or gives a complex engineering, debugging, research, or deliverable task requiring iterative verification.
---
# goal

Verification-driven autonomous execution mode. Locks concrete acceptance criteria up front, executes end-to-end without unnecessary stops, and audits real observed evidence before concluding.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Lock Verifiable Acceptance Criteria
- Translate the request into a concise numbered checklist of concrete, observable pass conditions (passing test outputs, clean builds, verified edge cases, or complete deliverables).
- Pause to ask only if a required target or irreversible/paid boundary is genuinely ambiguous; otherwise start immediately.

### 2. Execute Autonomously with Strict Discipline
- Work straight through the checklist without asking "should I continue?" after trivial steps.
- **Anti-laziness**: Trace real root causes in source; never weaken/delete tests, never add arbitrary `sleep` hacks or `except Exception: pass`, never fabricate tool output.
- **Minimal necessity**: Keep changes surgical and scoped; avoid unrelated refactors or formatting churn.
- **Pivot after 2 failures**: If the same command or hypothesis fails twice, stop repeating it—inspect real diagnostics and change strategy (apply `/boost` reasoning).
- **Honest environment disclosure**: If the current session has no execution tools (pure text chat), deliver complete artifacts, run a rigorous static edge-case audit, provide exact runnable verification commands, and clearly mark runtime checks **Not Executed Locally**.

### 3. Safe End-to-End Verification (When Execution Tools Exist)
- Exercise real workflows matching the change (happy path -> boundary/invalid inputs -> error/cancel recovery -> reload/persistence), inspect live responses and logs, and clean up temporary test data.

### 4. Mandatory Pre-Completion Evidence Audit
Before concluding, check every acceptance criterion against actual observed output from this session:
- Separate **Verified (observed output)** vs. **Not Verified / Environment-Limited**.
- If any verifiable criterion failed or remains unchecked without an external blocker, loop back, fix, and re-verify before finishing.

## Gotchas
- Never equate effort spent with verified completion.
- Never claim tests "passed" unless you observed the passing output in this session.
