---
name: handoff
description: Distill a long conversation or milestone into a concise, fact-verified Handoff document to compact context and continue cleanly in a fresh session. Use when the user says "/handoff", "/compact", "生成交接文档", "整理交接", "压缩上下文", "新开对话继续", or wants a clean baseline for a new thread.
---
# handoff

High-fidelity session compaction and cross-thread continuity mode. Replaces lossy summaries with an authoritative, fact-verified Handoff Brief under ~120 lines.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Verify Authoritative State Strictly Read-Only
- Do NOT edit code, commit, or restart services during `/handoff`.
- Strip out superseded drafts, disproved hypotheses, and obsolete numbers so only current truth survives.
- Explicitly distinguish **Verified Facts** from **Not Run / Unverified Items**.

### 2. Draft the Compact Handoff Brief (<=120 Lines)
Omit empty sections:
1. **Baseline & Current Status**: Project/topic, version/branch or cutoff date, current phase.
2. **Completed & Verified**: Concrete deliverables, `file:line` or commit SHAs, observed test results.
3. **Hard Red Lines & Constraints**: Protected files/paths, safety, permission, or cost gates.
4. **Immediate Next Entry Point**: Prioritized open tasks, exact first files/commands to inspect, recommended next Skill.
5. **Known Risks & Unverified Gaps**: Honest list of everything NOT tested yet and active blockers.

### 3. Deliver Cleanly
- Output the complete copy-ready Handoff Brief directly in chat so the user can paste it into a fresh conversation with a clean context window.

## Gotchas
- Never exceed ~120 lines; a bloated handoff defeats context compaction.
- Never leak secrets, tokens, passwords, or credentials into the Handoff.
- Always include an explicit **Not Verified / Not Run** note whenever checks were skipped.
