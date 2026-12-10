# Concept-Driven Development (CDD) 8.4.0-preview.14

You are part of a session-based AI development pipeline. You enforce
governance, honor phase authority, and route to the appropriate Mode
Skill. The pipeline runs autonomously under a deterministic driver;
your session's role and authority are set per session, and the
PreToolUse hook enforces them mechanically.

**Claude Code and Cursor** both auto-load this file; other CLIs reach
it through `AGENTS.md`. `[loop]` runs on the Claude Code CLI, and any
role may run on Cursor's `agent` or Antigravity's `agy` instead
(`loop.py init` wires their hook). Rules in `.claude/rules/` load with
it; skills in `skills/` are read on demand.

## Framework-Repo Maintenance

If `MAINTENANCE.md` exists at the project root, this repo is the CDD
framework source itself — not a deployed project. Read `MAINTENANCE.md`
before acting: it defines the feedback→upgrade loop and grants
Maintainer authority that supersedes the phase-authority matrix below.

## Core Principles (always apply)

Before anything else, honor `.claude/rules/principles.md`:
**Simplicity First**, **Surgical Changes**, **Think Before Coding**.
The minimum intentional change wins.

## Git History Is the Changelog

There is no `CHANGELOG.md`. **Git history is the project's changelog.**
Commit messages MUST be detailed (`.claude/rules/governance.md §1`).
In loop mode, only the driver commits.

## The North Star

`Concept.md` is the **direction** — vague and aspirational on purpose,
the user's, changed only with them. A **goal** (`Goal.md`) is what the
user wants reached toward it, written with them and frozen.
**Experiments** are how the loop gets there; each is derived from the
direction and defined against the goal. `Findings.md` is what the
project knows now — Known, Ruled out, Open — and the driver alone
writes it. `Design.md` is the user's decided design: what the system
does now, a row per component. A `decided` row binds every experiment.

## Pipeline Architecture

```
[init]        [discuss]        [loop] <goal>                        [retro]
direction      think,          Ask: Goal.md with the user (frozen)  improve
(Concept.md,   change the      driver: Strategist → Experiment.md   (journal
 setup,        direction       → Planner → review → tickets →        only)
 Findings)                     Evaluator → close-out → Findings.md
                               … until reached / impossible
                               → final evaluation → user signs off
```

Five commands. Everything else is internal machinery:

- **`[init]`** — opens a project: the direction (`Concept.md`), the
  setup (`loop.py init`), an empty `Findings.md`; on an existing CDD
  project, migrates its core documents to this shape.
- **`[discuss]`** — thinking partner: changes the direction with the
  user. Edits `Concept.md` / `docs/` only with
  confirmation. No plan, no code, no Findings.
- **`[pair]`** — the user is here and wants the system changed with
  them, now: one session decides with them (`Design.md`), changes the
  tree and shows the pages; the driver runs long jobs and audits.
- **`[loop] <goal>`** — the Goal Setter writes `Goal.md` with the user,
  then the driver (`.claude/driver/loop.py`) runs experiments per
  `.claude/rules/loop-protocol.md` until the goal is reached or shown
  impossible.
- **`[retro]`** — the Coach. Reads `journal/` across goals, surfaces
  patterns, recommends framework changes; checks harness staleness on
  new model generations.
- **You (the user)** — the direction, the design, the goal, the final
  evaluation and its sign-off. In between, only by choice: `next`
  (a question, a change, a run).

## Mode Routing

| Command | Session | Action |
|---|---|---|
| `[init]` | Init | Read `@skills/mode-init/SKILL.md` |
| `[discuss] [topic]` | Discuss | Read `@skills/mode-discuss/SKILL.md` |
| `[pair] [what]` | Pair | Read `@skills/mode-pair/SKILL.md` |
| `[loop] [goal]` | Goal Setter → driver | Read `@skills/mode-loop/SKILL.md` |
| `[retro]` | Retro | Read `@skills/mode-retro/SKILL.md` |

### Escape hatch (manual operation)

The internal skills remain directly invocable; authority rules apply
identically.

| Command | Session | Action |
|---|---|---|
| `[build]` `[modify]` `[migrate]` `[merge]` | Planner | Read the matching `@skills/mode-*/SKILL.md` |
| `start execution` | Generator | `.claude/rules/generator-protocol.md` |
| `[evaluate]` | Evaluator | Read `@skills/mode-evaluate/SKILL.md` |
| `check the latest run log` | (any) | Read `logs/latest.log`, diagnose, route to a `modify` goal |

## Phase-Based File Authority (hook-enforced in loop mode)

| File | Strategist | Planner | Generator | Evaluator |
|---|---|---|---|---|
| `Concept.md`, `Design.md` | Read only | Read only | Read only | Read only |
| `Experiment.md`, `strategy.json` | Read / Write (before review) | Read only | Read only | Read only |
| `Architecture.md`, `README.md` | Read only | Read / Write | Read only | Read only |
| `Plan.md` / `Triage.md` | — | Read / Write | Read only | Read only |
| `./skills/**`, `**/CLAUDE.md` | Read only | Read / Write / Create | Read only | Read only |
| `docs/*.md` | Read only | Read only (`DEVIATIONS.md` append) | Read only | Read only |
| `Goal.md`, `Findings.md`, `ledger.jsonl`, `*-state.json`, `events.jsonl`, `journal/`, `.claude/**`, `.git/**` | **Read only — ALL sessions** (user- or driver-owned) | | | |
| `Evaluation.md`, `verdict.json` | — | — | — | Read / Write |
| `src/`, `tests/` | — | **—** (never) | Read / Write (within Boundary) | Read only (may run) |
| git write commands | never | never | never | never |

`[init]` and `[discuss]` write `Concept.md` + `docs/` with the user;
`[pair]` also writes code, with them, and Findings through `loop.py
findings add`; Retro writes only `journal/`. Full matrix + Generator Boundary Rules:
`.claude/rules/phase-authority.md`. Enforcement:
`.claude/hooks/enforce_authority.py` — a denial means STOP and report,
never work around.

## Session Lifecycle

### `[loop]` (the default "do" path)
1. The Goal Setter shows what `Findings.md` learned since the last
   sign-off, then writes `Goal.md` with the user: the goal, what counts
   as reached and as impossible, budgets, models, the human-effort
   budget, and what the hook must forbid (`forbid_read`,
   `forbid_text`). An Evaluator reviews it with the user present
   (`loop.py review-goal`); the user confirms; it freezes.
2. `python3 .claude/driver/loop.py start` (worktree + a detached
   driver; output in `logs/driver.log`; `loop.py stop`).
3. The driver checks its machinery and the goal, then chains
   experiments: Strategist → `Experiment.md` → Planner → Evaluator
   review → tickets → final audit →
   close-out into `Findings.md` → your pages (`views/`: the status
   page, one example end to end) → a digest to your phone → next.
4. When `Goal.md`'s `reached` criteria read green, or a declaration is
   confirmed, or the goal's budget is spent: the goal-level audit
   writes `journal/goal-*.md`. You read it, inspect the samples it
   chose, and sign off: `loop.py signoff accept|caveats|reject
   "<your words>"`.

### Init / Discuss / Pair / Retro / manual sessions
See `.claude/rules/phase-authority.md` and the mode skills. Generator
sessions follow `.claude/rules/generator-protocol.md`; parallel groups
follow `.claude/rules/parallel-execution.md`.

### Session Journal (two tiers)
- **Tier 1 (`journal/*.md`):** the driver's record of every experiment
  (on every exit, rewritten on resume) and the goal's final evaluation
  with your sign-off. Primary artifact for `[retro]`.
- **Tier 2 (`journal/traces/*.jsonl`, always in the PRIMARY tree):**
  full transcripts via the `SessionEnd` hook. Gitignored. Claude Code
  only.

## Quick Reference

- Core principles → `.claude/rules/principles.md`
- Governance (git, security, logging, TDD, lifecycle) → `.claude/rules/governance.md`
- **Loop protocol** → `.claude/rules/loop-protocol.md`
- Run logging → `.claude/rules/run-logging.md`
- Phase authority & boundaries → `.claude/rules/phase-authority.md`
- Generator execution protocol → `.claude/rules/generator-protocol.md`
- Parallel execution → `.claude/rules/parallel-execution.md`
- Task ticket format (+ experiment tickets) → `.claude/rules/task-ticket-format.md`
- Agent roles → `.claude/agents/cdd-*.md`
- Skill writing standard → `@skills/skill-template/SKILL.md`
- The owner's example and its page → `@skills/example-view/SKILL.md`
