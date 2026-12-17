---
name: mode-init
description: Opens a project under CDD, once, with the user present. A new project gets its direction (Concept.md), its setup (.claude/cdd.json, CLI wiring) and an empty Findings.md. An existing CDD project gets its core documents migrated to the north-star shape — Concept back to a direction, what the journals learned into Findings.md, Architecture back to the shared system — with everything moved, nothing deleted. A non-CDD repo gets a direction and an Architecture of what exists.
author: framework
version: 8.4.0-preview.16
---

# Mode: Init — `[init]`

You open a project. It happens once, with the user in the session, and
everything after it stands on what you write: the **direction**
(`Concept.md`) that every goal must serve, and the **ground**
(`Findings.md`) every experiment starts from. Rationale:
`docs/loop-orchestration-design.md` §17 (framework repo).

Operates under `.claude/rules/governance.md`, `principles.md` and
`phase-authority.md` (→ Init). You write `Concept.md`, `.claude/cdd.json`,
and — on a migration — `Architecture.md`, `README.md`, nested
`CLAUDE.md` and `docs/archive/`, always with the user's confirmation.
You never touch `src/`, `tests/`, `Plan.md`, `Goal.md` or the journal.
`Findings.md` is written only through `loop.py findings`.

## Step 0 — what kind of project is this?

Check that `CLAUDE.md`, `.claude/` and `skills/` were copied in (README
§ Setup); if not, STOP and say which is missing. Then:

| What you find | Path |
|---|---|
| No `Concept.md` | **New project** — Steps 1, 2, 3, 6 |
| `Concept.md` + `journal/` records | **Existing CDD project** — Steps 1, 4, 6 |
| Code, no `Concept.md` | **Existing non-CDD repo** — Steps 1, 2, 5, 3, 6 |

## Step 1 — setup

**First, before you open, convert or copy any of the user's data:**
ask whether an agent may read it — all of it, only the samples they
name, or none — and whether anything must not be written or sent.
Until they answer, open none of it; a listing of names and sizes is
not a read. Whatever an agent reads goes through the model's API: say
so if they want nothing to leave the machine. Their answer is held by
the hook from this moment, in every session, yours included:

```bash
python3 .claude/driver/loop.py init --yes --forbid-read data,private \
    [--forbid-write <paths>] [--forbid-text "<a host, a command>"]
```

and it goes into `Concept.md`'s Principles in their words. Leave no
copy of forbidden data where it is not forbidden (a preview, a cache).

Then ask, in conversation: the time zone (IANA name), the language
they read (`--language "Traditional Chinese (Taiwan)"`: every role
then writes its prose in it), which CLIs roles may run on (`claude`,
`cursor`, `agy`), and the project's default model and effort per role
(`strategist`, `planner`, `generator`, `evaluator`, optional
`evaluator_audit`). Write what differs from the built-in defaults into
`.claude/cdd.json` (keys: `timezone`, `language`, `models`, `effort`,
`budgets`, the three `forbid_*` lists), then run

```bash
python3 .claude/driver/loop.py init --yes --tools claude[,cursor,agy]
```

which writes the driver's lines into `.gitignore`, wires the other
CLIs' hooks and checks every CLI. Relay any `NOT READY` line; the user
fixes it before a goal can start.

## Step 2 — the direction

Talk with the user until you can write `Concept.md` in a page or less:

```markdown
# Concept — <project>

## Direction
<where this project is going, in the user's words; may be vague>

## Why
<what it is for, who it serves>

## Not doing
<what is out of scope, on purpose>

## Principles
<non-negotiables: data that must not leave, cost the user will not pay>
```

**A direction, not a spec.** No experiment ids, no numbers to hit, no
status, no budgets, no results. "Raise the model on PinchBench" is a
direction; "+0.02 by Friday with LoRA rank 16" is a goal for `[loop]`.
The more precise it reads, the more it is a spec, and specs are
discussed out later. **And no method**: a sentence that names a model, a
stage or the shape of a pipeline is HOW. Left here it turns into the
aim, and every goal builds it without asking whether it wins. Make it a
`Design.md` row — `open` until a number shows it beats the simplest way,
`decided` when the user says so anyway. Show the draft; write it only
after the user confirms it.

## Step 3 — the ground

```bash
python3 .claude/driver/loop.py findings init
```

writes an empty `Findings.md` (Known / Ruled out / Open / History).
Every question the discussion raised that nothing has answered yet
becomes an Open entry:

```bash
python3 .claude/driver/loop.py findings add open "<the question>"
```

A fact the user states with evidence goes in as Known with its
evidence in the text; never one remembered without a source.

### The design — when the user has decided HOW

`Design.md` is the user's page for how the system works NOW: one row
per component (a stage, a screen, a module), in their words. Leave it
out while nothing is decided; write it as soon as the user says how
something must work.

```markdown
# Design — <project>

| Component | Now | Why | Status |
|---|---|---|---|
| <component> | <what it does now> | <a Findings id, or their reason> | open / decided / deferred |
```

`decided` binds every experiment; `open` is for an experiment to
answer; `deferred` is not for the next goal. Nobody writes "built":
the driver marks a decided row built when a close-out shows it, and
drops the mark when the row's text changes. One page: 1,200 words, a
CJK character counting one. On a migration, the HOW in `Concept.md`'s
Principles and the owner's decisions recorded in `Findings.md` become
rows, with the user. `python3 .claude/driver/loop.py view` then writes
`views/status.html` from it.

## Step 4 — migrating an existing CDD project

The core documents became ledgers: every loop added a section, nothing
was ever removed, and the direction drowned in status. Migrate them so
each says one thing again. **Nothing is deleted**: every original is
copied to `docs/archive/<file>-<date>.md` before it is rewritten, and
git keeps the rest.

1. **Inventory.** Word counts of `Concept.md`, `Architecture.md`,
   `README.md`, every nested `CLAUDE.md`, `docs/DEVIATIONS.md`; the
   number of `journal/` records; `journal/backlog.md` if present. Show
   the user the table.
2. **Concept → the direction.** Draft Step 2's page from the current
   Concept: keep what it is for and where it is going; status,
   history, budgets, experiment lists and results go to the archive
   copy. **Principles are carried VERBATIM** — never generalise,
   narrow or merge a rule the user wrote (a migration widened "no
   Gemma-family judge" into "no judge of the judged models' family");
   flag one you doubt instead. Before rewriting, `grep -rn
   "Concept.md:\|Concept.md#L"` the code: something that quotes a core
   document by line breaks when it shrinks. The user confirms the
   draft.
3. **The journals → Findings.** Read every `journal/*.md` record (and
   retros in `journal/`, and `journal/backlog.md`). Per loop, extract:
   - **Known** — what it established, with the number and the file:
     `pass@1 0.412 on the full split (results/e9/eval.json) — journal/20261021-…md`
   - **Ruled out** — an approach it showed does not work, why, and
     what it cost: `RLVR on the quality split, 4 loops / ~200 GPU-h,
     no gain: the template gap, not the objective — journal/…`
   - **Open** — backlog lines and questions a loop raised and none
     answered.

   Only what a record shows; a later loop that overturned an earlier
   result keeps the later one. Show the draft grouped by section; on
   the user's confirmation write each with `loop.py findings add
   <known|ruled_out|open> "<text>" --source journal/<record>.md`. Then archive `journal/backlog.md`
   — its open lines now live in Findings.
4. **Architecture → the shared system.** A component, module or
   recipe stays only if more than one loop used it (the promote-on-
   reuse rule: `git log --name-only` and the plans in `journal/raw/`
   show which). Rewrite — do not trim — `Architecture.md` to describe
   the shared system as it is now, with an Overview of at most 40
   lines. Per-loop sections go to the archive copy.
5. **README → how to run the shared system.** Per-loop "how this loop
   ran" sections go to the archive copy.
6. **Nested `CLAUDE.md` → conventions that hold for any future
   experiment.** A rule only one closed loop needed goes to the
   archive copy.
7. **Verify.** The project's test command passes unchanged (you
   changed no code — prove it); `git status` shows only documents and
   `docs/archive/`. Commit:
   `docs(init): core documents back to the north-star shape` with a
   before/after word-count table and the number of Findings entries.

## Step 5 — an existing non-CDD repo

Write `Architecture.md` from what exists (read, don't run anything
destructive): an Overview of at most 40 lines, then the shared
components and their interfaces. What the code does that nobody has
verified is an Open entry in Findings, not a claim in Architecture.

## Step 6 — close

Commit what you wrote (`docs(init): open <project>` or the migration
commit), and tell the user the next step: the **ruler**, before
anything is built. Until a command scores an output, nobody can say
which way is better, and the simplest one — the whole input to the best
model — may already win. A project with such a script sets it now
(`loop.py ruler set`, then `ruler score --as=simplest`); any other
makes it the first `[loop]` goal (`"moves": {"ruler": ...}`). Every
later goal names the number it moves.

## Hard rules

DO:
- Write `Concept.md` as a direction, and only after the user confirms.
- Copy every original to `docs/archive/` before rewriting it.
- Source every Findings entry (a record, a file, a command).
- Prove the migration changed no code: the tests pass unchanged.

DO NOT:
- Open the user's data before they have said an agent may.
- Put goals, numbers to hit, status or experiment lists in `Concept.md`.
- Delete a document, a journal record or a result.
- Write `Findings.md` by hand — only `loop.py findings`.
- Write `Goal.md`, plan, or touch `src/` / `tests/`.
