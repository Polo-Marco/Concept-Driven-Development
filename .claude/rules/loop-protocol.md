# Loop Protocol

The `[loop]` pipeline: the user states a goal once, a deterministic
driver runs one experiment after another toward it — each a fresh
Strategist / Planner / Generator / Evaluator chain — until the goal is
reached or shown impossible, and only then hands it back. Each rule's
incident: `docs/loop-orchestration-design.md` §17 (framework repo).

## Where the human is

At the **front** — `[init]` sets the direction (`Concept.md`), the
`[loop]` Ask phase writes the goal with the user (`Goal.md`), and
settles whatever only they can judge — and at the **end**, the final
evaluation. In between only when the direction is wrong: a confirmed
`redirect` stops the goal until the user changes `Goal.md`. They may
also come in by choice: `next` sets the next experiment,
`end-experiment` ends the running one, `stop` then `[pair]` changes
the tree. No gate waits for a person — unless `Goal.md`
asks for one (`"human_gate": "first-plan"`: the first experiment's plan
waits for `approve` / `reject`), because a constraint protects
something no close-out can undo. The other exception is a
machine that cannot continue (a dead host, a lapsed login, a full disk,
an outage past its wait): the driver alerts and stops; `start` resumes
where it stopped.

## Control principles

1. **The driver is dumb.** `.claude/driver/loop.py` is a deterministic
   state machine. It spawns sessions, parses JSON artifacts, branches
   on verdicts, enforces budgets, owns long-running processes, writes
   `Findings.md`, and is the ONLY thing that commits.
2. **Sessions are fresh and short.** Each runs headless (`claude -p`)
   with selective context and a role file (`.claude/agents/cdd-*.md`).
3. **Authority is enforced.** The PreToolUse hook
   (`.claude/hooks/enforce_authority.py`) decides per role (`CDD_ROLE`
   / `CDD_BOUNDARY`). A denial means STOP and report; working around it
   is a protocol violation.
   - `Write`/`Edit` are decided exactly. `Bash` is scanned for write
     targets (redirects, `tee`, `sed -i`, `mv`/`cp`, `rm`, `dd`) and git
     subcommands, on the RESOLVED target: a quoted span, a heredoc body,
     a comment and a `grep` pattern are data; anything unresolved
     (`$VAR`, `python3 -c`) fails OPEN by design.
   - A shell write is DENIED when it hits a core file, `Goal.md`,
     `Experiment.md`, `Findings.md`, `journal/`, the machinery
     (`.claude/`, `.git/`) or is a git write. Any other shell write the
     matrix would refuse is LOGGED to `logs/bash-writes.log` and
     allowed; the Evaluator reads that log, and every audit is
     restored afterwards. Real confinement is the VM plus the worktree.
   - A role on Cursor (`agent`) or Antigravity (`agy`) is held by the
     same hook, wired fail-closed in that CLI's own file (`loop.py
     init`); a tool the hook cannot map is denied.
   - `/tmp` is scratch and `logs/` writable for every role.
   - A git location variable (`GIT_DIR`, `GIT_WORK_TREE`, …) set
     outside `/tmp` is denied; after each session the driver puts
     back HEAD, its branch and `.git/config` (`git_restored`).
   - `Goal.md`'s `forbid_read` (reading a path, by any tool, a reader
     command, or copying or archiving its directory, bar the whole
     project into `/tmp`; running it stays allowed), `forbid_write` (a
     path no role may write, through any tool) and `forbid_text` (any
     call containing the string, except the audit's own record,
     `Evaluation.md` / `verdict.json`, which may quote what was denied)
     are denied to every role. A git reader reads what its
     pathspecs do not exclude (`:!<path>`). Read and
     Grep reach the hook only if `.claude/settings.json`'s matcher names
     them; `machinery()` refuses a goal with `forbid_read` otherwise.
   - Denials go to `logs/denials.log` and surface as `hook_denials`.
     Denying a command that merely NAMES a protected file is a hook
     defect: report it, do not route around it.
4. **Change HOW, never WHAT.** `Goal.md` is the user's, frozen for every
   session. An agent may choose the next experiment and the plan; it
   never changes what counts as reached. `Experiment.md` is frozen once
   its review passes; its criteria are re-read only when a gate clears
   or at a resume (`criteria_amended`).
5. **Trial provenance.** A launched trial's config is immutable; any
   parameter change is a new trial via REPLAN, recorded in the ledger.
6. **Anything rule-bound is decided by code, not by a model.** Before
   anything is spent: `machinery()`, `goal_problems()`,
   `require_isolation()`; per experiment `contract_problems()`,
   `experiment_problems()`, `preflight()`, `evidence_gate()` (nothing
   may already exist at a path a criterion reads). `plan_problems()`
   sends a plan back when more than one ticket can write a criterion's
   `source`, or more than eight are still to run. An experiment holds
   12 bars and a goal's `reached` 15; values only reported go under one
   `reports` criterion (`budgets.max_*`). `check_criteria()` reads every criterion off disk. All
   fail CLOSED.
7. **Deterministic is necessary, not sufficient.** `check_criteria()`
   proves a number met its bar, not that it was earned; provenance is
   the Evaluator's, which must EXECUTE rather than read. A criterion is
   `metric@source`; it is evidence once its owning ticket ran
   (`criteria_due()`), and its FIRST green always buys an audit.

## The goal

```
Goal.md (frozen) + Findings.md
  → Strategist: next Experiment.md (answers an Open entry; every outcome
    pre-registered)  — or strategy.json "reached" | "impossible" |
    "redirect" → Evaluator CONFIRM ends (or, redirect, pauses) the goal
  → per experiment: Planner → Evaluator contract review (OK|REVISE)
      → gate clears itself on OK with no CRITERIA CONCERN /
        OPEN ASSUMPTION — otherwise the experiment ENDS
      → `plan(loop):` commit
      → per ticket: Generator (bearings + smoke → TDD) → Trial
        → output gate + check_criteria() + regression guard
        → Evaluator → verdict.json
      → PASS commit / RETRY ≤3 / REPLAN (re-reviewed) / ESCALATE ends it
      → final: check_criteria(), THEN Evaluator provenance
  → close-out: Evaluator drafts what it taught; the driver writes it
    into Findings.md, archives the record, commits `exp(loop):`, pushes
    a digest
  → Goal.md `reached` criteria green and the human step done (Mode 7,
    with `human_display`), a confirmed declaration, or the goal budget
    spent ("unreached", not "impossible") → final evaluation
    → the user signs off
```

An experiment ends **done** (criteria met, audit PASS), **answered**
(an outcome its contract pre-registered: `escalation_kind: result`),
or **ended** (a defect, a refused gate, its budget). All three are
closed out and the chain goes on. Only **machine** (infrastructure)
stops the driver.

## What the driver guarantees

- **Contract review**: one full round, then one of the change, while
  the plan phase spent under half of `max_usd`. It blocks only on a
  check it names (K1–K5) with its consequence; the rest is carried. A
  deterministic refusal costs no round. After round two an open K3
  (irreversible or forbidden spend) ends the experiment; any other
  blocker rides as carry. Re-reviews count toward
  `budgets.max_review_rounds`.
- **A retry carries WHY**: the last rejecting verdict.
- **Output gate**: before any audit, every **Output:** path exists, a
  ticket with a Run Command left a log written during this dispatch, a
  ticket with a Test Contract left `logs/tdd-red-<n>.log`, and no
  criterion it OWNS reads red. A miss is a RETRY; no audit is bought.
- **Audit cadence**: first green and the final pass are always audited
  on `models.evaluator`. `evaluation_cadence` `milestone` (the default)
  audits a ticket that runs a trial, writes a criterion's `source`,
  precedes a Trial ticket or says `Audit: required`; the others wait
  for that audit, which covers them (`per-iteration`: every ticket;
  `final-pass`: none between). A per-ticket audit is skipped for
  `Audit: deferred` and for a Trial ticket whose Generator changed
  nothing; it uses `models.evaluator_audit` when named. An audit leaves
  no trace: files it changed besides `Evaluation.md`/`verdict.json` are
  restored.
- **A panel of evaluators** (`models.panel` in `Goal.md` or
  `.claude/cdd.json`, two or more models; never from `Experiment.md`)
  reviews the goal, a declaration and the conclusion, and the contract
  and first green of a **counted** experiment (`"counted": true`, or a
  criterion whose `source` the goal's `reached` reads) — each member blind,
  in its own snapshot of the tree, in parallel. The driver combines:
  a review or a first green is blocked only by a `blockers` entry whose
  evidence it reproduces (a quote in a file, a command whose output
  contains `expect`); an unbacked concern is carried as advice, and a
  gate concern counts only when most members raised one. A declaration
  goes by majority (a tie rejects). The conclusion shows every member's
  audit. One usable verdict decides alone, disclosed.
- **Carry**: `carry` lines reach every later dispatch until a verdict
  lists their id as `resolved`. A `backlog` line opens with its kind:
  `defect:` is carried instead, `fact:` becomes Known, `question:` Open,
  `debt:` (or none) stays in the record. Open carry becomes Open.
- **Adjudication (Mode 3)** for a Generator stop, an exhausted retry
  cap or a trial dying twice alike: REPLAN / RETRY / ESCALATE.
- **Dead sessions**: re-dispatched once. Connectivity deaths stop the
  clock and probe every 60 s up to `budgets.max_network_wait_min`
  (default 120), then the machine cannot continue. An Evaluator that
  wrote no verdict is asked once more.
- **Trial checks**: no model watches a trial. The driver kills on its
  own clock — `stall` is `now − max(mtime(log), mtime(writes:))` against
  `stall_min` (none, no stall kill) — and on a `kill_on:` string of the
  Monitor Profile appearing in the log tail; a kill is a crash-class
  RETRY. `Deadline:` is optional; it sizes the poll and warns once at
  1.5×, never kills.
- **Budgets**: an experiment's are clamped to what the goal has left;
  the goal's (`max_usd`, `max_experiments`, optional `max_gpu_hours`)
  end the chain — with money left, the Strategist first gets one last
  word: a declaration only, reviewed like any other. The final
  evaluation may pass `max_usd` by 10%. Goal budgets hot-reload from
  `Goal.md`. `max_wall_hours` meters driver runtime, not the calendar.
- **The owner's pages**: at each close-out the driver runs
  `scripts/example.sh` (one input end to end, writing
  `views/example.html`) and rewrites `views/status.html`: `Design.md`'s
  rows and which a close-out showed built, the experiments, Findings.
  A missing or failing example is told to the next Strategist.

## User commands

```bash
python3 .claude/driver/loop.py review-goal    # Mode 0, with the user
python3 .claude/driver/loop.py review-goal --accept [G<n>] "<why>"
python3 .claude/driver/loop.py start          # detached, or resume
python3 .claude/driver/loop.py stop           # start resumes
python3 .claude/driver/loop.py approve | reject "<why>"   # a human_gate
python3 .claude/driver/loop.py status
python3 .claude/driver/loop.py findings       # what is new since the last sign-off
python3 .claude/driver/loop.py view           # the owner's pages, now
python3 .claude/driver/loop.py pair start | pair end "<what was decided>"
python3 .claude/driver/loop.py next "<the next experiment>"
python3 .claude/driver/loop.py end-experiment "<why>"
python3 .claude/driver/loop.py pause-after "Phase N, Step M"  # after it PASSES; start resumes
python3 .claude/driver/loop.py note "<what you changed and why>"
python3 .claude/driver/loop.py signoff accept|caveats|reject "<your words>"
```

- `review-goal` blocks only on seven fixed checks (C1–C7), each blocker
  with the wrong ending it would cause and evidence the driver
  reproduces; items get ids, the user accepts one with a reason, and
  at most five questions come back. Two rounds are bought: the goal,
  then the change; after that each open item is the user's to close.
  What they accepted is listed in the final evaluation.
- `start` runs the driver detached (`logs/driver.log`); it refuses an
  unreviewed goal, a signed-off goal left unmerged, and no `notify.sh`
  (`--no-push`: you watch `status`).
- `signoff` writes your words into the final evaluation, archives
  `Goal.md`, commits, and prints the merge.
- `pair start` / `pair end`: `skills/mode-pair/SKILL.md`. No driver
  starts meanwhile.

**Push:** `.claude/driver/notify.sh` (see the `.example`) receives
every event; a person reads `experiment_done`, `goal_finished`,
`goal_redirect` and `machine_stopped`.

## Machine-readable artifacts

| File | Writer | Reader |
|---|---|---|
| `Goal.md` (`## Contract`) | the user, in the Ask phase; frozen | driver, all roles |
| `Experiment.md` (`## Contract`) | Strategist; frozen after review | driver, all roles |
| `strategy.json` | Strategist | driver, Evaluator (Mode 5) |
| `Findings.md` | driver only (from the close-out draft) | every role, the Ask phase |
| `Design.md` | the user (`[init]`, `[discuss]`) | every role; `design_problems()` |
| `verdict.json` | Evaluator | driver |
| `ledger.jsonl`, `*-state.json`, `events.jsonl` | driver only | Planner (REPLAN memory), resume, status, push |

The ledger is the experiment's memory, `Findings.md` the goal's.

## Scope guards

- One goal per worktree, its experiments run one at a time;
  merge conflicts are the user's — no auto-resolution.
- Five user commands (`[init]`, `[discuss]`, `[pair]`, `[loop]`,
  `[retro]`). A sixth must be demanded by a retro, not anticipated.
