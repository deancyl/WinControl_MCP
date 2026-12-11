---
name: boost
description: Run hypothesis-driven deep reasoning and root-cause debugging for hard bugs, race conditions, deadlocks, flaky timeouts, encoding/network issues, or performance bottlenecks. Use when the user says "/boost", "用 boost 模式", "深度排障", "深挖根因", "诡异 bug", "偶发故障", "死锁", "竞态条件", or when quick fixes failed.
---
# boost

Disciplined multi-hypothesis falsification and surgical root-cause debugging mode. Replaces blind trial-and-error with source-verified causal proof.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Freeze the Crime Scene & Trace Full Call Chain
- **Read-only precedence**: If stacked with `plan` or `review`, execute Steps 1–3 only (root-cause report, zero mutations).
- Capture exact error messages, stack traces, status codes, timing, and recent changes BEFORE restarting any failing service or clearing logs.
- Trace `caller -> callee -> locks/awaits -> state -> error handling -> config` at exact `file:line`. Never trust log wording alone; label unverified guesses explicitly as **Unverified Hypothesis**.

### 2. Formulate 2–4 Competing Hypotheses
- Rank plausible root causes by evidence fit (avoid tunnel vision on the first guess).
- Define **one concrete falsification test** per hypothesis that cleanly distinguishes it from alternatives.

### 3. Run Cheapest Falsification & Deterministic Repro
- Run read-only or isolated diagnostics first to eliminate wrong hypotheses fast.
- Narrow down to a minimal deterministic reproduction (or source+log causal proof) before writing any fix.
- If all hypotheses fail, generate new ones from observed evidence instead of random parameter tweaking.
- Without execution tools (pure chat), provide exact minimal falsification commands/probes for the user to run and report back.

### 4. Minimal Surgical Fix & Regression Proof (If Not Read-Only)
- Apply the smallest fix resolving the proven root mechanism. Zero shortcut patches (`sleep`, broad `except: pass`, weakened tests).
- Add/update a focused regression test covering the failure mode and boundaries, then re-verify both regression tests and the real failure path.

### 5. Concise Root-Cause Report
- Report: **Confirmed Root Cause (`file:line` + observed evidence)**, **Eliminated Hypotheses**, **Minimal Fix & Verification Output**, and **Remaining Unverified Items**.

## Gotchas
- Never restart a broken process before capturing its live state and logs.
- Never turn a targeted bug fix into an unrequested refactor.
