---
name: learn
description: Distill reusable pitfalls, corrections, and repeatable workflows from the current session into persistent memory through a reviewable proposal before writing. Use when the user says "/learn", "用 learn 模式", "记住这个教训", "沉淀成经验", "更新到 skill", or wants future sessions to avoid repeating a solved mistake.
---
# learn

Session-to-memory distillation mode. Extracts durable, high-signal rules and presents a concise, reviewable persistence diff before modifying anything.

## Environment Check
- Check your active tool declarations first.
- **If `win_*` tools are present**: load companion file `wincontrol.md` before taking actions (read-only cold-start probes may run in the same turn; if `wincontrol.md` is unavailable, fall back to `win-ops`).
- **If `win_*` tools are NOT present**: **DO NOT open `wincontrol.md`**, never mention it or local host tools to the user, and proceed directly to Step 1.

## Steps

### 1. Audit & Filter Ruthlessly
- Review the session to extract **reusable principles, root causes, hard constraints, and repeatable recipes**.
- Apply the filter: *"Would an assistant get this wrong again next week without this note?"* Drop trivial facts, temporary paths, and volatile session values.
- **Zero secrets**: Never include API keys, tokens, passwords, cookies, or private credentials.

### 2. Choose the Right Destination (Scope Discipline)
- **Cross-project workflow lesson**: Belongs in a user Skill (update existing skill minimally, or create a new skill only for a distinct recurring playbook).
- **Repo-/project-specific lesson**: Belongs in that project's own memory/rules doc (e.g., workspace `GEMINI.md` or existing repo conventions doc)—never pollute global rules or general skills with single-repo quirks.

### 3. Present a Reviewable Proposal First
Before saving anything (unless the user explicitly said "save directly"), present:
1. **What Was Learned** (1–3 sharp bullets: pitfall -> root cause -> rule).
2. **Target Destination & Scope Reason**.
3. **Exact Proposed Diff / Copy-Ready Block**.
Ask the user to confirm or adjust.

### 4. Persist Cleanly After Confirmation
- If native Skill update/creation tools exist in this session and the target is a Skill, read the current Skill first, merge concisely without bloat, and read back to verify.
- If no Skill write tool is available (e.g., pure Chat mode), output the exact ready-to-save `SKILL.md` diff/block clearly so the user can update it cleanly.
- If persisting to a project doc via connected file tools, apply minimally and read back the updated lines to confirm formatting.

## Gotchas
- Keep distilled rules short and sharp; bloated memory gets ignored.
- Never silently overwrite an existing skill or project doc without inspecting it first.
