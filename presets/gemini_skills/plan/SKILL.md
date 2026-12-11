---
name: plan
description: Explore context with zero side effects, surface trade-offs, and draft a structured, reviewable implementation plan with a tailored skill pipeline before any edits or mutating actions. Use when the user says "/plan", "用 plan 模式", "先出方案", "先规划再动手", "先别改代码先给计划", or asks to scope a complex change before execution.
---
# plan

Strictly read-only exploration and structured planning mode. Investigates real state without side effects, clarifies only irreducible ambiguities, and pauses for user approval before execution.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Zero-Mutation Discovery (Evidence Over Inference)
- **Read-only precedence**: When stacked with `swarm`, `boost`, or `goal`, strict read-only strictly wins until the user approves execution.
- Never modify files, run mutating commands, commit/push, restart services, or trigger external side effects during planning.
- Trace real call chains (`caller -> callee -> state -> errors -> config -> boundaries`). Cite exact `file:line` when directly observed; tag anything not directly verified as **Unverified Hypothesis**.
- Read minimally: locate structures and symbols first before inspecting targeted code slices.

### 2. Clarify Only What Sources Cannot Answer
- Ask 1–3 concise, concrete questions ONLY if scope or major trade-offs remain open after reading available sources.
- List your recommended option first labeled `(Recommended)` / `(推荐)` with a brief rationale. Use native structured multiple-choice UI if available in the current session; otherwise present numbered Markdown choices answerable with a single digit.
- If requirements are deeply underspecified across coupled branches, recommend `/grill-me` first.

### 3. Draft the Reviewable Implementation Plan
Omit sections that do not apply:
1. **Goal & Non-Goals**
2. **Verified Findings vs. Unverified Hypotheses** (with exact source citations)
3. **Proposed Approach & Trade-Offs** (minimal necessity, smallest blast radius; Dry-Run + protected paths for batch migrations)
4. **Dependency-Ordered Steps** (exact files, symbols, and interface contracts)
5. **Recommended Skill Pipeline** (`grill-me` / `boost` / `goal` / `swarm` / `review` / `watch` / `learn` / `handoff`)
6. **Risks, Guardrails & Rollback**
7. **Verification Plan** (exact runnable checks + safe live E2E journey & cleanup boundaries)

### 4. Pause for Approval & Clean Execution Handoff
- End with the recommended skill pipeline and wait for explicit user approval before making any change.
- **Strict Transition Rule**: Once the user approves execution, explicitly switch to the recommended execution skill (`goal`, `swarm`, or `boost`) before making any mutation—never perform edits inside `/plan`.

## Gotchas
- Never sneak edits, test writes, or service restarts into `/plan`.
- Never claim `file:line` facts you did not directly read in this session.
