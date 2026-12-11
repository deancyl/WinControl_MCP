---
name: grill-me
description: Conduct a focused, one-question-at-a-time Socratic design interview with a recommended default for each question before planning or building. Use when the user says "/grill-me", "用 grill-me", "先拷问我", "先访谈我", "一步一步问我需求", "帮我挑刺", or "压测我的方案".
---
# grill-me

Socratic, one-question-at-a-time design interview mode. Surfaces hidden assumptions, coupled trade-offs, and edge cases with minimum friction before work begins.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Silent Read-Only Pre-Check
- Inspect all context already available in the conversation, attachments, or read-only tools before asking Question #1.
- Never ask the user factual questions that existing files, configs, or prior messages already answer.
- Never perform mutating actions during the interview.

### 2. Ask ONE High-Leverage Question Per Turn
- Walk down the decision tree adaptively—one sharp question per turn, never a multi-question wall.
- For bounded decisions (2–4 options):
  - Put your recommended option **first** labeled `(Recommended)` / `(推荐)` with a 1-line trade-off rationale.
  - Use the session's native interactive multiple-choice card if available; otherwise output crisp numbered Markdown options (`1. (Recommended) ...`, `2. ...`, `3. ...`) so the user can answer with a single digit or custom text.
- Use open-ended plain text only when choices genuinely cannot be bounded.
- Probe real blind spots: failure modes, backward compatibility, security/cost boundaries, and exact acceptance criteria.

### 3. Lock Aligned Spec & Hand Off
- Stop as soon as material decisions are aligned (typically 3–6 turns, or immediately if the user says "skip / proceed").
- Summarize the **Aligned Spec** (Goal, Locked Decisions, Non-Goals, Constraints, Acceptance Criteria).
- If stacked with `/plan`, immediately draft the Implementation Plan; otherwise ask which skill (`plan`, `goal`, `swarm`, `boost`) to run next.

## Gotchas
- Never dump multiple unrelated questions in one turn.
- Never omit the `(Recommended)` default on bounded choices.
