# Phase-Based Authority & Boundary Rules

## Core Principle

Authority is determined by the active session type, not the model.
The user owns the direction (`Concept.md`) and the goal (`Goal.md`).
The Strategist writes only the next experiment's contract.
The Planner Session has full authority over the other core files.
The Generator Session has zero authority over core files.
The Evaluator Session has zero authority over everything except
`Evaluation.md`.
The Discuss and Retro Sessions never touch code (see below).

## File Authority Matrix

| File | Planner | Generator | Evaluator |
|---|---|---|---|
| `Concept.md` | **Read only** | **Read only** | **Read only** |
| `Architecture.md` | Read / Write | **Read only** (selective) | **Read only** |
| `README.md` | Read / Write | **Read only** | **Read only** |
| `Plan.md` / `Triage.md` | Read / Write | **Read only** (mark `[x]`) | **Read only** |
| `./skills/**` | Read / Write / Create | **Read only** | **Read only** |
| `**/CLAUDE.md` (nested) | Read / Write / Create | **Read only** | **Read only** |
| `docs/*.md` (originals) | **Read only** | **Read only** | **Read only** |
| `docs/DEVIATIONS.md` | Read / Append | **Read only** | **Read only** |
| `Evaluation.md` | — | — | Read / Write |
| `journal/*.md` | Append | Append | Append |
| `src/`, `tests/` | — | Read / Write (within Boundary) | **Read only** (may run) |

Loop additions: `Goal.md`, `Findings.md`, `ledger.jsonl`,
`loop-state.json`, `goal-state.json`, `events.jsonl` are **read-only
to ALL sessions** (user- or driver-owned; hook-enforced).
`Design.md` is the user's decided design: `[init]` and `[discuss]`
write it with them, and no session of a loop does. The user's forbid
lists (`Goal.md`, `.claude/cdd.json`) bind every session, interactive
ones included.
`Experiment.md` and `strategy.json` are the **Strategist's** — the only
files it may write, before the contract review freezes them (the driver
writes `Experiment.md` for the owner's change or run).
`verdict.json` is Evaluator-writable only. `.claude/**` and `.git/**` — the hook, the
driver, settings, git hooks — are read-only to ALL sessions. In loop
mode git commits are DRIVER-only, and so is `journal/`: no session
commits or appends, including the Planner.

There is no `CHANGELOG.md` — git history is the changelog.
`docs/` originals are user-maintained; only the user (and the Discuss
Session, with confirmation) edits them.

## Init, Discuss & Retro Session Authority

These sessions exist to *think* and to set direction, not to build.
None touches `src/`, `tests/`, `Plan.md`, or `Triage.md`.

| File | Init | Discuss | Retro |
|---|---|---|---|
| `Concept.md`, `Design.md` | Read / Write (with the user) | Read / Write (with user confirmation) | **Read only** |
| `docs/*.md`, `docs/inbox.md` | Read / Write (migration archive) | Read / Write (with user confirmation) | **Read only** |
| `Findings.md` | Seed via `loop.py findings add` (with the user) | **Read only** | **Read only** |
| `Architecture.md`, `README.md`, `**/CLAUDE.md` | Read / Write (migration, with the user) | **Read only** | **Read only** |
| `skills/` | **Read only** | **Read only** | **Read only** |
| `journal/*.md` | **Read only** | **Read only** | Read / Write (retro summary) |
| `src/`, `tests/` | **Read only** | **Read only** | **Read only** |

- **Init** runs once per project, with the user present: the direction,
  the setup, and on an existing project the migration of its core
  documents (`skills/mode-init/SKILL.md`). It deletes nothing a
  migration moves: it goes to `docs/archive/`.

- **Discuss** is the only agent session (besides the user) allowed to
  edit `docs/`. It applies edits only after the user confirms them, and
  it writes NO `Plan.md` and NO code.
- **Retro** reads `journal/` to surface patterns; it may write a retro
  summary into `journal/` but changes nothing else.

## Pair Session Authority

`[pair]` is the user and ONE session changing the tree together
(`skills/mode-pair/SKILL.md`). `loop.py pair start` opens it; from then
on the hook holds the session: it may write code, tests, the core
files and — each change confirmed by the user — `Design.md`, and it
commits (`pair:`), never pushes. `Goal.md`, `journal/`, `.claude/**`
and whatever the user forbade stay closed to it; `Findings.md` it
writes only through `loop.py findings add`, and a long run it starts
only through `loop.py pair run`. `loop.py pair end` has one Evaluator
audit everything it committed. No driver runs in that tree meanwhile.

## Strategist Session Authority

The Strategist (`.claude/agents/cdd-strategist.md`) runs between
experiments. It may READ everything and run read-only probes. It
writes ONLY `Experiment.md` or `strategy.json`, never code, never a
core file, never `Goal.md` or `Findings.md`. It chooses HOW the goal is
pursued, never WHAT counts as reached.

## Generator Boundary Rules

During a Generator Session, the agent MUST stop the session if ANY of
these are true:

1. The task requires creating a file, endpoint, component, or DB table
   not in `Architecture.md`.
2. The task requires modifying a file outside the ticket's **Boundary**.
3. The test contract is ambiguous or missing a case encountered.
4. Two parts of the spec contradict each other.
5. A dependency or tool is needed that is not in the tech stack.
6. The code requires an architectural decision not already documented.
7. A Reference Doc and the spec contradict, with no entry in
   `docs/DEVIATIONS.md` resolving the conflict.

**On stop (manual mode):** Commit progress so far with a descriptive
message explaining what was completed and what failed. The user can then
start a Planner session to resolve the gap, or `git reset` and retry. In
loop mode, report `STATUS: stopped` and why; the driver commits.

### Parallel Workers (subagents)

When the Generator fans out a Parallel Group
(`.claude/rules/parallel-execution.md`), each worker is a Generator
worker and inherits Generator authority exactly:

- It may write ONLY within its own ticket's `Boundary` (which is disjoint
  from every sibling's), and read only that ticket's selective context.
- It obeys every Generator Boundary Rule and Prohibition below. If it
  would breach them, it stops and reports — it does not improvise.
- It NEVER commits, NEVER marks tickets `[x]`, NEVER modifies core
  files, and NEVER spawns further workers. Only the main thread commits.

## Generator Prohibitions

During a Generator Session, the agent must NEVER:
- Propose architectural solutions.
- Work around a spec gap.
- Add TODO placeholders as a substitute for stopping.
- Create files outside the Boundary.
- Modify Concept.md, Architecture.md, README.md, Plan.md/Triage.md,
  skills, any `CLAUDE.md` (root or nested), or any file under `docs/`.
- Read Architecture sections beyond Overview + the ticket's
  **Architecture:** field (selective loading is mandatory). Nested
  `CLAUDE.md` files for touched directories ARE loaded as read-only
  context.
- Work around a PreToolUse denial. A denial means STOP and report —
  the hook is the authority matrix, mechanically enforced. This covers
  shell writes too (`echo x > Architecture.md`, `sed -i ... Plan.md`),
  not just the `Write`/`Edit` tools. Where the hook cannot see — an
  interpreter escape such as `python3 -c` — the prohibition still binds;
  the absence of a mechanical block is not permission.

## Evaluator Prohibitions

During an Evaluator Session, the agent must NEVER:
- Modify code, tests, skills, or core files.
- Edit `docs/` (including `DEVIATIONS.md`).
- Commit anything.
- Make architecture decisions — only flag gaps in `Evaluation.md`.
