---
name: swarm
description: Partition broad work into 2-4 non-overlapping tracks with locked interface contracts and independent verification. Use when the user says "/swarm", "用 swarm 模式", "多智能体并行", "拆成多个 worker", "分工并行并独立验收", or gives a task splitting cleanly into independent modules, files, or research tracks.
---
# swarm

Hub-and-spoke multi-track orchestration with upfront Interface Contracts and strict Author-vs-Verifier separation.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Check Fit & Lock Interface Contract Card
- Only use `swarm` when work genuinely divides into 2–4 disjoint files, modules, or research tracks (for tight single-track work, route to `goal` or `boost`).
- **Read-only precedence**: If stacked with `plan` or `review`, strict read-only applies across every track and the Verifier.
- Lock an **Interface Contract Card** before any execution: exact owned files/scope per track, exported signatures/schemas, hard "do not touch" boundaries, and minimal-necessity discipline.

### 2. Execute Tracks According to Real Session Concurrency
- **When native parallel subagent spawning is available**:
  - Act as Coordinator: spawn 2–4 job-named Workers (`Parser Worker`, `UI Worker`) with 100% self-contained cold-start briefs (scope, contract card, `file:line`/output evidence rule, `[done] <summary>` format).
  - Wait for ALL dispatched workers to finish before synthesizing; never leak half-flight findings.
- **When native subagent spawning is NOT available (single-thread session)**:
  - **Never pretend to spawn parallel subagents.** Explicitly state that you are running **Sequential Isolated Tracks + External Evidence Verification**: execute Track A, Track B, Track C strictly within their contract boundaries, leveraging parallel batch tool calls where available.

### 3. Independent Verification (Author != Verifier)
- **With subagents**: Spawn a fresh **Independent Verifier** (or Red-Team Fact-Checker for read-only swarms) to audit real diffs, tests, contract drift, shortcut patches, and scope creep. Verifier reports with exact `file:line`; owning Author fixes (never let Verifier silently edit author files). Replace any worker looping twice on the same defect.
- **Without subagents (mitigating self-review bias)**: Do NOT review from memory. Re-fetch raw diffs/files and run independent verification commands from scratch; judge strictly against the Interface Contract Card and raw tool outputs, listing every unverified gap honestly.

### 4. Unified Coordinator Summary
- Report per-track `[done]` outputs, Verifier findings and verified command evidence, and any remaining blockers or unverified checks.

## Gotchas
- Never fake parallel subagents in a single-thread session.
- Never allow two tracks to edit the same file concurrently.
