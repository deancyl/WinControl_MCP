---
name: review
description: Perform a strictly read-only, severity-ranked (P0/P1/P2) review and concise walkthrough of code changes, diffs, pull requests, configs, or deliverables before shipping. Use when the user says "/review", "用 review 模式", "帮我审查代码", "code review", "提交前检查", "审查 PR", or "做个 walkthrough".
---
# review

Strictly read-only adversarial quality and risk audit. Ranks real defects by severity (`P0`/`P1`/`P2`) with exact citations and delivers a crisp walkthrough without modifying anything.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Gather Full Enclosing Context Strictly Read-Only
- **Read-only precedence**: When stacked with `swarm` or `boost`, strict read-only wins across all tracks.
- Never edit files, commit, push, merge, or restart services during `/review`.
- Do not judge diff hunks in isolation: inspect full enclosing functions, callers/callees, related tests, and config/schema files. Clearly flag anything outside visible scope as **Unchecked**.

### 2. Audit Six High-Signal Dimensions
1. **Correctness & Edge Cases**: Logic errors, null/empty/boundary handling, races, state dead-ends, contract drift.
2. **Anti-Laziness / Shortcut Patches**: Arbitrary `sleep`, swallowed exceptions, weakened/deleted tests, hardcoded hacks.
3. **Minimal Necessity & Modularity**: Unrelated refactors, formatting churn, scope creep, monolith bloat.
4. **Regressions & Backward Compatibility**: Existing callers, API/config schemas, persisted state, migrations.
5. **Security & Hygiene**: Exposed secrets/tokens, injection/path traversal, unsafe permissions, leftover debug code.
6. **Verification Reality Check**: Clearly separate static/mock coverage vs. real runtime/E2E verification.

### 3. Deliver Structured Review & Walkthrough
- **Verdict**: `Approve` / `Approve with minor notes` / `Request changes` (+ 1-line reason).
- **Walkthrough**: 2–5 crisp bullets explaining what changed and how pieces interact.
- **Findings (`P0` Blocker / `P1` Important / `P2` Nit)**: Omit empty tiers; cite exact `file:line`, concrete impact, and minimal fix.
- **Verification Coverage**: Explicitly separate Verified vs. Not Run / Outside Scope.

## Gotchas
- Never auto-fix files during `/review` unless the user asks afterward.
- Never fabricate line numbers or pad solid changes with nitpicks.
