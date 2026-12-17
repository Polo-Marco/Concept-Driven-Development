# Loop Orchestration — v8.0 Design

> Status: **shipped**. Implemented in 8.0 and hardened through 8.1.9;
> this file is kept as the as-designed record — why the loop is shaped
> the way it is — not as a description of the code. Where the two
> disagree, `.claude/rules/loop-protocol.md` is current and this is
> history. Known divergences: the human gate count settled at three
> (plan, replan, escalate) with mid-loop `[Halt here]` removed in 8.1;
> the deterministic gates, the plan-evidence check and the runtime
> clock were all added after this was written.
>
> Written 2026-07-14 in a Discuss session; revised same day against
> current external guidance (see §14).
>
> Motivating evidence (per MAINTENANCE.md, changes must cite feedback):
> - `journal/feedback-inbox.md` entry 2026-07-14 (five items:
>   multi-planning, worktree isolation, planner→generator control,
>   long-run execution jobs, orchestration).
> - `journal/from-tcocrai-retro-20260713-2.md` (the delegated-loop
>   pilot: sound output, five control-structure defects).
> - External review (§14): Anthropic's long-running-harness posts
>   (2025-11, 2026-03), Cognition's context-engineering principles,
>   2026 orchestration surveys.

## 1. Goal

Let the user state a goal (e.g. *"check whether SFT gate 1 passes"*),
approve one plan, and walk away. The pipeline plans, executes,
monitors, evaluates, and replans by itself until it produces an answer
— or escalates. Human moves from *in* the loop to *on* the loop.

## 2. Design principles

1. **The orchestrator is dumb.** A deterministic driver (small script,
   state machine) controls the loop. LLM intelligence lives *inside*
   phase sessions; control flow is auditable code. This is the direct
   fix for tcocrai retro defect #1 (role fusion): the driver calls all
   phases; **the Planner calls nobody**.
2. **Sessions stay separate and short.** Each phase runs as a fresh
   headless session (`claude -p`) with selective context. Process
   boundaries = session boundaries. Long-running jobs belong to the
   driver, never to a live session.
3. **`Goal.md` is agent-immutable.** No session type may edit the goal
   or its success criteria — only the user. A loop that can move its
   own goalposts is a Goodhart machine.
4. **Trial provenance is sacred.** A launched trial's config is
   immutable. Any parameter change = kill + new trial ID via REPLAN,
   recorded in the trial ledger. Crash-recovery with identical config
   is the only same-trial relaunch.
5. **Authority is enforced, not prose.** Restricted agent definitions +
   a `PreToolUse` hook make violations impossible, not discouraged
   (retro defect #2).
6. **Simplicity First still binds.** The driver is ~150 lines plus
   config. File-based state (`Plan.md`, `Evaluation.md`, `journal/`)
   is already the message bus; v8.0 adds no databases, no daemons
   beyond the driver, no new subsystems.

## 3. User surface: three modes

| Command | Role | What it does |
|---|---|---|
| `[discuss]` | Think | Unchanged from 7.0. |
| `[loop] <goal>` | Do | Ask phase → writes `Goal.md` → Planner writes `Plan.md` → **user approves once** → driver runs Generate → Monitor → Evaluate → (Replan) until `PASS` / `ESCALATE` / budget exhaustion. |
| `[retro]` | Improve | Unchanged from 7.0. |

### Where the 7.0 modes go

- `[build]`, `[modify]`, `[migrate]`, `[merge]` → **goal types** in
  `Goal.md` (`build | modify | experiment | migrate | merge`). The
  Planner skill branches on type; merge keeps reverse-engineer-first,
  modify keeps the Triage sub-flow. The `mode-*` skills become an
  internal library.
- `start execution` → issued by the driver after plan approval; no
  longer a user command.
- `[evaluate]` → the Evaluator agent, dispatched by the driver each
  iteration. Skill remains manually invocable as an escape hatch.
- `check the latest run log` → absorbed by the Monitor step.

Manual 7.0-style operation remains possible: the driver calls the same
skills a user would. Zero new concepts on the fallback path.

**Hold the line:** no `[monitor]`, no `[batch]` commands. Monitoring
is a driver duty; batch is `[loop]` over a queue of goals. A fourth
command must be demanded by a retro, not anticipated.

## 4. The loop

```
Goal.md  (user-owned: success criteria, budgets, escalation rules)
   ↓
driver spawns Planner (fresh session) → Plan.md (tickets, typed by goal)
   ↓
driver spawns Evaluator (contract review, §4a)
   → satisfiable? testable? boundaries sane? → OK | REVISE (back to Planner)
   ↓
────── HUMAN GATE: user approves Plan.md + budgets, once ──────
   ↓
loop:
   driver spawns Generator     → bearings + smoke test (§4b),
                                 implements / launches trial, exits
   driver polls job; every N min spawns Monitor (cheap model)
        Monitor → HEALTHY | INTERVENE | KILL+ESCALATE
   driver spawns Evaluator     → metrics vs Goal.md → verdict.json
   branch:
     PASS      → journal, housekeeping, notify user with the answer
     RETRY     → re-dispatch same ticket (max 3, as 7.0)
     REPLAN    → fresh Planner + Evaluation.md + trial ledger (max N)
     ESCALATE  → stop, notify user
   budget check each iteration (iterations, GPU-hours, wall-clock, $)
```

### 4a. Contract review (new, pre-gate)

Before the human gate, the driver spawns the Evaluator once to review
`Plan.md` against `Goal.md`: is every Spec step executable with only
the inputs available at that point (satisfiability)? Are the
success/metric contracts testable? Are Boundaries sane and disjoint
where grouped? On `REVISE`, the Planner gets the findings and
re-plans (max 2 rounds, then ESCALATE to the user). This upgrades the
tcocrai satisfiability fix from a Planner *self*-check to an
independent check, catches impossible specs before GPU spend, and
mirrors the "sprint contract negotiation" that Anthropic's harness
found load-bearing (§14). Cost: one cheap Evaluator call.

### 4b. Bearings + smoke test (every Generator session)

Each Generator session starts with a scripted get-bearings routine:
read git log + trial ledger, run the environment's smoke test
(`init.sh` / Run Command) — fix an inherited broken state *before*
starting new work. This extends 7.0's once-per-loop Green State Check
to every iteration, per Anthropic's harness findings (§14).

Verdict routing rule: **metric-based failures → RETRY/REPLAN; protocol
failures → ESCALATE immediately.** Protocol failures include: Boundary
breach attempt, worker stop (spec gap / unsatisfiable step), missing
deliverable (silent worker death), missing artifacts. Retrying an
impossible spec burns GPU budget on a defect no trial can fix.

## 5. `Goal.md` schema (user-owned, agent-immutable)

```markdown
# Goal: [one line]

**Type:** build | modify | experiment | migrate | merge

## Success Criteria            ← measurable, machine-checkable

Predictable shape so the markdown → JSON translation is mechanical
rather than interpretive. Each states metric, comparison, threshold,
the file carrying the number, and why it matters (v8.1):

1. **[Name]** — `[metric]` in `[path/to/file.json]` is `[op] [value]`.
   [Why this is the right bar; what a failure would mean. This prose is
   what the Evaluator's contract review compares the JSON against.]

## Preflight — what must be true before the loop starts   (v8.1)

The driver runs these before spawning the Planner; any failure aborts
without spending a model call. One check type: a shell command whose
exit code decides. A check must print no secrets — the driver discards
its output and logs only name + exit code (governance §2).

1. **[Name]** — [what it establishes].
   `check: [shell command, exit 0 = pass]`

**Budgets:**
- Max iterations: [N]
- Max replans: [N]
- Max GPU-hours: [N]        ← experiment goals
- Max wall-clock: [hours]

**Escalation rules:**
- [conditions beyond protocol failures that must page the user]

**Evaluation cadence:** per-iteration | final-pass
   ← per-iteration for experiments and frontier tasks; final-pass for
     routine builds well within model capability (§14, revision 4)

**Environment:** [VM / GPU / paths — what the Planner's env audit checks]
```

**Machine mirror (`goal.json`).** The `[loop]` Ask phase writes the
success criteria, preflight checks, budgets, and cadence into a
`goal.json` the driver parses and the PreToolUse hook write-protects.
Rationale: models are measurably less likely to inappropriately edit
JSON than Markdown (Anthropic feature-list finding, §14) — and the hook
makes it impossible regardless.

**Direction of authority (v8.1).** `Goal.md` is the SOURCE OF TRUTH and
`goal.json` is a DERIVED translation of it. Humans read and edit the
markdown; the Ask phase translates; the driver reads only the JSON. If
the two disagree, the markdown is right and the JSON is a bug.

This introduces one new failure mode — **derivation drift**. The prose
says "≥ 0.85 on the full set" and the JSON records
`{"value": 0.85, "source": "results/gate1.json"}`, with the full-set
qualifier surviving only in the prose. Because `check_criteria()` gates
on the JSON, a lossy translation silently redefines "done", and with no
mid-loop human checkpoint (v8.1 removed `[Halt here]`) nothing catches
it later. Two controls, both cheap:

1. The Ask phase reads the contract back **by the JSON's semantics**,
   closing with "nothing else is checked" — which forces out qualifiers
   that never made it across.
2. The Evaluator's contract review audits the translation
   (**Faithful?**) before the human gate. This is maker–checker applied
   to the translation step: the agent that wrote the JSON is not the
   agent that approves it.

## 6. Experiment tickets (new ticket variant)

For `Type: experiment`, tickets replace the Test Contract with:

```markdown
**Hypothesis:** [what this trial should demonstrate]
**Trial:** [exact launch command, teed to logs/trial-<id>.log]
**Metrics Contract:** [metric names + where they are written]
**Success Threshold:** [metric vs value; maps to Goal.md criteria]
**Monitor Profile:** [poll interval; known failure signatures]
```

All other ticket fields (Boundary, Depends On, Architecture, Skills to
Load) are unchanged. The Planner self-check gains one bullet
(satisfiability — see §9), now backstopped by the contract review
(§4a).

**Spec granularity rule (per goal type).** Anthropic found that
granular technical detail specified upfront *cascades errors* into the
implementation when wrong (§14) — and the tcocrai unsatisfiable spec
was exactly such a cascade. Resolution:

- Stay detailed about **outcomes and interfaces**: metrics contracts,
  function signatures at boundaries, error types, Boundary files.
- Go light on **implementation path**, especially for `experiment`
  goals where the path *is* the unknown — specify the hypothesis and
  how success is measured, not the steps to get there.
- 7.0-style full detail remains right for `build`/`modify` tickets
  where the Generator must not improvise on shared surfaces.

## 7. Machine-readable verdict

`Evaluation.md` keeps its prose audits; the Evaluator additionally
writes a sidecar `verdict.json` the driver parses (JSON, not a
Markdown block — same corruption-resistance rationale as `goal.json`):

```json
{
  "verdict": "PASS | RETRY | REPLAN | ESCALATE",
  "reason": "[one line]",
  "evidence": ["metric values", "test counts", "file refs"]
}
```

**Evaluator input hygiene (retro defect #4 / rec #3):** the driver
constructs the Evaluator prompt from the diff, `Plan.md`, `Goal.md`,
and metrics only — never the Planner's or Generator's self-assessment.
The neutral probe replaces the suspicion list: *"Is any part of this
diff not specified by the plan? If so, judge it."*

## 8. Trial ledger (REPLAN memory)

One JSONL record per iteration, appended **by the driver** (not by
agents) to `ledger.jsonl` in the loop's worktree:
`{trial_id, hypothesis, config_hash, metrics, verdict, notes}`.
Every replanning Planner loads the ledger — otherwise iteration 7
re-proposes iteration 2's failed idea. This closes the "no process
memory" gap *inside* a loop, as `journal/` closes it across loops.

Handoff artifacts are load-bearing, not bookkeeping: with fresh
contexts per phase, the ledger + Plan.md + commit messages ARE the
system's memory (Cognition's context-sharing critique, §14). The
Generator's per-session progress notes (commit message + journal
append) carry the implicit decisions the next session needs.

## 9. Enforcement prerequisites (from the tcocrai retro — ship WITH v8.0)

| # | Change | Fixes retro defect |
|---|---|---|
| 1 | `.claude/agents/cdd-generator.md`, `cdd-evaluator.md`, `cdd-monitor.md` with restricted tool lists | #2 (honor-system authority) |
| 2 | `PreToolUse` hook: deny `git commit/add/reset/checkout` to workers; deny writes outside dispatched Boundary; deny `Goal.md` writes to ALL sessions | #2, goalpost immutability |
| 3 | One dispatch per ticket; driver commits between tickets | #3 (checkpoint gate) |
| 4 | Workers write run records to `journal/traces/` (or hook extended to sidechains) | #5 (unverifiable compliance) |
| 5 | Planner never edits `src/` — simplification is a Generator re-dispatch | #1 (role fusion residue) |
| 6 | Planner self-check bullet: *"Can each Spec step be executed with only the inputs available at that point?"* | the unsatisfiable spec |

These are prerequisites, not a parallel backlog: an autonomous loop
with honor-system guardrails is unauditable by construction.

## 10. Worktree isolation

Each loop runs in its own git worktree + branch
(`loop/<goal-slug>-<date>`); master stays clean; a runaway loop cannot
dirty the main tree. Merge-back after the loop closes:

- **v8.0:** driver merges fast-forward/clean merges; ANY conflict →
  ESCALATE to the user. One loop at a time (batch = sequential queue).
- **v8.1 (deferred):** concurrent loops; conflicted merge-back via a
  merge session using `[merge]`'s reverse-engineer-first discipline.

## 11. Monitor step

Every N minutes (per ticket's Monitor Profile) the driver spawns a
short, cheap session (log tail + latest metrics in, one token-cheap
judgment out):

- `HEALTHY` → keep going.
- `INTERVENE` → crash-class problem (OOM, NaN, dataloader death):
  driver kills, dispatches a Generator fix, relaunches **same trial**
  only if config is identical; else new trial ID.
- `KILL+ESCALATE` → unrecognized failure or repeated intervention:
  stop, page the user.

The Monitor never edits code or configs itself — it classifies; the
driver routes.

## 12. Scope

**v8.0:** 3-mode surface, driver + Goal.md/goal.json + experiment
tickets + contract review (§4a) + verdict.json + trial ledger +
Monitor + worktree-per-loop (sequential queue) + all §9 enforcement
items. Driver housekeeping: archive `Plan.md`/`Evaluation.md` per
iteration, prompt the feedback block at loop end (three retros running
flagged unclosed loops — housekeeping must be automatic, not
remembered).

**Evaluator calibration is expected work, not a defect.** Anthropic
took several tuning rounds (few-shot graded examples, reading
evaluator logs, fixing judgment divergences) before their evaluator
graded acceptably (§14). Budget the same for `cdd-evaluator`; the
`[retro]` loop is where divergences surface.

**Harness staleness review (new retro item).** Every harness component
encodes an assumption about what the model can't do on its own; those
assumptions go stale as models improve (§14). On each new model
generation, `[retro]` should ask: which loop components are still
load-bearing? Strip candidates one at a time — never in batches.

**v8.1 (earn it first):** concurrent loops + merge automation;
anything a retro demands.

**Out of scope:** CI enforcement, multi-user, non-git storage
(unchanged from Concept.md).

## 13. Open questions for the Maintainer session

1. Driver language/runtime (Python on the VM is the default guess) and
   where it lives in the template (`.claude/driver/`? `tools/`?).
2. Exact `claude -p` invocation set: per-phase system prompts, model
   tiers (cheap Monitor, mid Generator, strong Planner/Evaluator?).
3. Budget accounting source of truth (driver-side token/$ metering vs
   GPU-hours from the VM).
4. ~~Notification channel for ESCALATE/PASS.~~ **Resolved 2026-07-14
   → §16 (remote control).** Remaining choice: ntfy.sh vs Telegram
   bot as the concrete channel.
5. Does `[loop]`'s Ask phase run interactively in the user's session
   (likely yes — it needs the user) while everything after approval is
   headless?
6. Driver crash-resume: persist loop state (iteration count, budgets
   spent, current phase) to a `loop-state.json` so a VM restart resumes
   instead of restarting.

## 14. Review against current guidance (2026-07-14)

Sources reviewed:

- Anthropic, *Effective harnesses for long-running agents* (2025-11):
  initializer + coding agent, feature-list JSON, progress files, git
  checkpoints, get-bearings routine, end-to-end testing.
  https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents
- Anthropic, *Harness design for long-running application development*
  (2026-03): GAN-inspired generator/evaluator; final architecture is a
  three-agent **planner / generator / evaluator** harness communicating
  via files — independently convergent with CDD's phase split.
  https://www.anthropic.com/engineering/harness-design-long-running-apps
- Cognition, *Don't Build Multi-Agents* (+ later refinement): fresh
  contexts lose implicit decisions; multi-agent works "when writes
  stay single-threaded and the additional agents contribute
  intelligence rather than actions."
  https://cognition.com/blog/dont-build-multi-agents
- 2026 orchestration surveys: hybrid orchestration (deterministic
  skeleton, LLM tactics within bounds) is the emerging standard for
  high-stakes workflows; deterministic routing is cheaper and
  reproducible.

**Validated by the guides:** phase separation with an independent,
deliberately-skeptical Evaluator ("tuning a standalone evaluator to be
skeptical is far more tractable than making a generator critical of
its own work"); fresh sessions over compaction for long work (context
resets cure "context anxiety"); file-based handoffs; incremental
one-ticket progress with git checkpoints; deterministic driver.
The design also satisfies Cognition's refined principle: only the
Generator writes code, only the driver commits; Planner, Evaluator,
and Monitor contribute intelligence, not actions.

**Where this design goes beyond the guides:** the published harnesses
enforce rules with strongly-worded prompts ("It is unacceptable
to...") — the honor system the tcocrai retro condemned. Hook-based
enforcement (§9), budgets, the protocol-vs-metric escalation split,
worktree isolation, and trial provenance appear in none of them.
Their runs cost $124–$200 with no caps — Goal.md budgets are
justified.

**Revisions adopted from the guides** (already folded into the
sections above): contract review pre-gate (§4a); bearings + smoke test
per session (§4b); spec granularity by goal type (§6); JSON for
machine-critical state — goal.json, verdict.json, ledger.jsonl (§5,
§7, §8); configurable evaluation cadence + harness staleness review +
evaluator calibration expectation (§5, §12).

## 15. Proposal: v8.0 build order

Recommendation for the Maintainer session — three milestones, each
independently shippable, ordered so the safety layer exists before any
autonomy does:

**M1 — Enforcement + skeleton (no autonomy yet).**
`.claude/agents/` definitions, PreToolUse hook, goal.json protection,
per-ticket dispatch-and-commit. Prove it by re-running a tcocrai-style
delegated loop and watching the hook actually deny a violation.
Ships as v7.1 if desired — it hardens manual 7.0 use too.

**M2 — The loop, sequential, one goal.**
Driver (spawn/poll/parse/branch/budget/housekeep), Goal.md + goal.json
Ask flow, contract review, verdict.json, trial ledger, Monitor.
First real target: an actual SFT-gate goal on the GPU VM. Expect to
spend most tuning time on the Evaluator (§12). This is v8.0.

**M3 — Worktrees + queue.**
Worktree-per-loop, sequential goal queue, clean-merge-else-escalate.
Concurrency and merge automation stay in v8.1 until M2 retros are
clean.

Rationale for the order: M1 is the afternoon of work the tcocrai retro
already demanded and everything else assumes it; M2 delivers the
actual user value (goal-in, answer-out); M3 is containment and
throughput. Each milestone ends with a `[retro]` before the next
starts — the framework should be built the way it tells others to
build.

## 16. Remote control (phone)

Two layers, matching the two halves of the pipeline:

**Interactive half — Claude Code Remote Control.** The `[loop]` Ask
phase runs as an interactive Claude Code session in tmux on the VM
with Remote Control enabled (research preview, 2026-02). The user can
define the goal and approve the plan from the phone. Limits: one
remote connection per instance, terminal stays open, interactive
sessions only — it does NOT attach to the driver's headless
`claude -p` sessions.

**Autonomous half — the driver IS the control surface.** The running
loop is a script, not a session, so remote control = a message channel
to the driver:

- **Out:** per-iteration digests (trial ID, metric, verdict) from
  `ledger.jsonl`/`loop-state.json`, Monitor alerts, ESCALATE, PASS.
- **In:** minimal verbs — `status | approve | halt | abort |
  extend-budget`. The human gate blocks on an approval message
  instead of local input; same state machine.

Channel candidates (Simplicity First order): ntfy.sh pub/sub (~30
lines, no accounts) or a Telegram bot (inline approve/halt buttons,
~60 lines). SSH + tmux from the phone is the zero-build fallback.

Security: allowlist the user's device/chat ID on the command topic —
an open `approve` channel is a remote trigger for autonomous code
execution; keep secrets out of digests (`governance.md §2`). The phone
talks ONLY to the driver, never to Claude sessions — the remote
surface stays as dumb and auditable as the loop.

## 17. Rationale register (moved out of the rules in 8.1.21)

Until 8.1.20 every rule in `.claude/rules/` and `.claude/agents/` carried
its own incident narrative, version tag and journal citation inline.
That made the always-loaded set (CLAUDE.md + 8 rule files) ~15,000
words, read by every session including each Monitor poll, and turned
the rules into a second changelog (`journal/from-opd-pipe-retro-20261025.md`,
maintainer observation). The rules now state the rule; this register
keeps the WHY, one entry per rule, pointing at the record. `git log -p`
of each rule file holds the full original prose.

### Hook (loop-protocol.md §3)
- **Shell write-target scan** (v8.1): core files and Boundaries were
  unguarded on the shell path.
- **Denials visible; over-denial not free** (v8.1.9): a `2>&1` matched
  as a write to `goal.json` killed a read-only audit (2026-08-02).
- **Decide on the resolved target, never the token** (v8.1.11): eight
  false positives in aibench's first eight loops, 42 % of all stops —
  bare `>`, `>=`, quoted `--format`, heredoc body, `git log` batch,
  listing forms of `tag`/`stash`/`worktree`, `cp` trailing argument
  (which also LEAKED a write to `Architecture.md`).
- **Expansion is not a path** (v8.1.13): `$M` reached the role
  decision as a file called `$m`; assignments resolved per segment, a
  global last-write-wins fix failed OPEN on
  `M=Architecture.md; echo x > $M; M=/tmp/ok`.
- **Quoted span is data on the git net** (v8.1.14): `echo "--- git
  worktree ---"` and `grep "git commit"` denied; killed contract review
  round 3, driver read silence as REVISE.
- **Heredoc body is data on every scan** (v8.1.13): a Planner writing
  `cat > Plan.md <<'EOF'` denied for prose naming `git`.
- **Relative paths decided where the shell writes; quoted spans data
  on EVERY net** (v8.1.16): ~110 denials across twelve loops in the
  two 2026-09-02 retros; `cd` tracked per segment.
- **`/tmp` is scratch**: two-sided test (outside repo AND under
  `/tmp`), symlinks resolved.

### Gates and criteria (§6–7)
- **`check_criteria` fail-closed; first green buys an audit** (v8.1.6):
  the regression guard defends an unearned green as readily as a real
  one.
- **`metric@source` identity; `criteria_due`** (v8.1.12): six criteria
  under four names in one loop, thirteen under nine in another; a
  stable `latest.json` pointer started a loop with four criteria green
  off the previous loop's records — `evidence_gate()` refuses it.
- **`plan_problems()` single owner, file not tree** (v8.1.6): on
  2026-07-31 `results/` sat in four Boundaries; a schema ticket's
  fixture wrote `acc=0.6` and three criteria read green four
  iterations before the harness existed.

### Review and commits
- **Review bounded by money** (v8.1.7): two consecutive builds spent
  59 % of the run ($5.48, six sessions, zero tickets) before the gate.
- **Review EXECUTES the Wired? class** (v8.1.14): every aibench review
  finding was a read of a non-existent field/key/path; one passed
  review and stopped the Generator six minutes after the gate.
- **Review cap per loop across replans** (v8.1.17): 16 rounds across 6
  replans, ~$150 of $218 before any measurement, four replans were
  GOAL defects (`journal/from-agentrl-retro-20260918.md`, problem 5).
- **First review of each plan phase uncounted; cap checked before a
  revision is bought** (v8.1.19): DF M0 escalated "the contract keeps
  failing" after six first reviews of environment-fact replans.
- **Review remembered with the Plan.md hash** (v8.1.16): a restart
  mid-review re-bought the review of an unchanged plan.
- **`plan(loop):` commit at the gate** (v8.1.7): the first ticket commit
  carried Plan.md, Evaluation.md, Architecture.md and a budget edit —
  three authors in one commit.

### Verdict routing
- **Retry carries WHY; no-op twice escalates** (v8.1.6).
- **Generator stop adjudicated** (v8.1.15): REPLAN fired zero times in
  fifteen loops because its only entrance was a Mode-2 verdict; every
  plan defect woke a human (`journal/retro-20260824-aibench.md`).
- **Output gate** (v8.1.16): three PASSes in two aibench loops with
  nothing on disk, each caught one iteration and one opus audit later.
- **Retry cap adjudicated** (v8.1.16): three converging attempts
  stopped by the counter; attempt 4 passed on a human's say-so an hour
  later (`journal/from-aibench-retro-20260902.md`, problem 4).
- **Trial dying twice identically adjudicated** (v8.1.19): a vLLM OOM
  relaunched verbatim bought nothing (JEV loop 3).
- **Replan of an environment fact fixes the environment** (v8.1.17):
  the vLLM flashinfer `PATH` defect cost identical replans on 09-02 and
  09-08 (`journal/from-agentrl-retro-20260918.md`, problem 4).

### Dead sessions and outages
- **Dead session re-dispatched once** (v8.1.13): an API 529 on the
  first token read as ESCALATE on a loop whose 2.7 h trial had
  succeeded.
- **API error inside a valid result is dead too** (v8.1.17): `is_error:
  true`, exit 0 — the retry never fired for the fault it was written
  for (problem 8).
- **Connectivity death is a wait** (v8.1.19): 11 of 16 escalations and
  8 of 27 iterations in one deployment were a 15–80 min DNS outage
  billed as attempts (`journal/retro-20261015-cross-project.md`, B3).
- **Live Evaluator with no verdict asked once more** (v8.1.19): STAGES
  s8 21:15 woke a human for a forgotten last step.

### Monitor
- **Monitor memory; driver overrules** (v8.1.16): five of six kills
  across two campaigns were healthy trials — a per-call cost line read
  HEALTHY five polls and as a crash on the sixth.
- **Stall is the driver's clock** (v8.1.17): five healthy trials killed
  on a model's stall reading; one deployment patched its driver three
  times in three days toward this rule (problem 1).
- **Deadline sizes the poll, warns, never kills** (v8.1.19): a 25 h
  trial polled every 10 min cost 137 Monitor sessions and 23 % of its
  loop; ~2,600 polls across seven deployments decided nothing (S4, B12,
  B13). A 4× under-estimate on a healthy trial (JEVI) would have been a
  false kill. One loop paid $26 for 68 HEALTHY readings on an opus
  Monitor (v8.1.18).

### Gates, commands, housekeeping
- **Criteria re-read at a gate → `criteria_amended`** (v8.1.19): seven
  loops amended at a gate, six restarted the driver to load it (B7).
- **`approval_waiting` every 4 h; delegation rule** (v8.1.17): a plan
  gate outlasted a 24.6 h GPU rental with the driver silent.
- **`replan` is a command** (v8.1.15): the workaround was a tower
  hand-editing `loop-state.json` under a running loop (L5).
- **`pause-after`** (v8.1.19): lowering `max_iterations` as a pause
  landed 8 s after the next Step and deleted checkpoints (B9).
- **`note`** (v8.1.16): every agentRl loop had a hand in it that
  surfaced later as "the record does not match the run".
- **Driver writes the journal on every exit; Feedback block matched as
  a line** (v8.1.6, v8.1.17): 22 files held 53 `## Request` sections
  after nested rewrites.
- **`Filled by:`** (v8.1.19): seven deployments ran delegated; in 22
  loops the user's voice appeared in one block.
- **`close` refuses a template block** (v8.1.17): six of 22 loops
  closed on the untouched template (problem 7a).
- **`close` copies ledger + events to `journal/raw/`; traces into the
  PRIMARY tree** (v8.1.19): three deployments lost every trace of a
  campaign when the worktree was removed.
- **Budgets hot-reloadable; worktree copy wins; seeded once** (v8.1.6,
  v8.1.9): a resume re-copied the primary tree's goal and reverted an
  approved budget raise twice in one loop.
- **`max_wall_hours` meters runtime** (v8.1.7): a loop that sat 3.6 h
  at the gate escalated the instant the approval landed.
- **Preflight `first-start`** (v8.1.19): ten loops failed every restart
  on a "`<dir>` absent" check and hand-edited `goal.json` (B8).

### Ticket format
- **Under ten minutes or it is a Trial** (v8.1.16): eight abandoned
  runs across six iterations, each killing vLLM mid-flight
  (`journal/from-agentrl-retro-20260902.md`, problem 3).
- **`;` not `&&` for the sweep**: rebuild-v2's standing rule 8.
- **Monitor Profile enumerates noise** (v8.1.16): the one loop that did
  killed nothing healthy (`journal/from-aibench-retro-20260902.md`,
  problem 1).
- **Deadline from a measured number** (v8.1.17): a 540-min cap from a
  mean over a rising series; a 900-min cap assuming ~52 min where the
  airline domain took ~155 (problem 3).
- **Infra errors are metrics** (v8.1.20, R7): three outage-tainted
  files read green at the free gate (DF M0 it 24–25).
- **`Disk:` is a contract** (v8.1.16): 54 GB/iteration filled the
  volume at iteration 7 and killed the driver mid-write (problem 6).
- **Consumers grep** (v8.1.16): three manual sessions in one week
  shipped importers in no Boundary (`journal/from-aibench-retro-20260902.md`,
  problem 6).
- **GPU-free config probe** (v8.1.17): nine of 49 replans were framework
  configuration facts found by a failed GPU smoke (problem 2).
- **Numbers name their probe** (v8.1.20, R1): six replans in one
  deployment, three escalations in another, the sole bad loop of a
  third (`journal/retro-20261015-cross-project.md`, S2).
- **What a stop strands** (v8.1.20, R8): 29 GB and 58 GB left twice,
  three later preflights tripped (STAGES; PB pb13).
- **Never destroy evidence before its replacement exists**: both arms'
  ten repeats discarded before the new protocol ran
  (`journal/from-aibench-retro-20260902.md`, problem 9).
- **Exercise a pinned harness's runtime path** (2026-08-02): three
  escalations at tickets 7–8 for one under-tested Step 1.
- **`Audit: deferred`** (v8.1.20): one deployment bought 19 audits of
  no-code Trial re-runs, all PASS, nothing found.
- **No test reads the live goal; no test writes under a `source` tree**
  (v8.1.16, v8.1.20 R6): rebuild-v2 `tests/CLAUDE.md` rules 1, 2, 7;
  `results/s0-setup/serve_check.json` overwritten twice.

### Evaluator
- **Grounded?** (v8.1.13): 2026-08-18 the plan gave the live probe
  three read paths of the nested shape
  (`journal/from-aibench-retro-20260819.md`).
- **Earnable?** (v8.1.15, v8.1.20): a never-measured `>= 0.90`
  escalated at 0.8978 hours after the science was finished; six of
  seven deployments on 2026-10-15 paid for a recalled number.
- **Wired? one paste per criterion** (v8.1.16): a criterion named a key
  the harness cannot emit; three rounds of reading passed it
  (`journal/from-agentrl-retro-20260902.md`, problem 2).
- **Ceiling** (v8.1.7): three review passes that each rebuilt a
  four-ticket plan cost 59 % of the loop
  (`journal/retro-20260731-toy-816.md`, problem 2).
- **Plant one failure on first green** (v8.1.20, R10): six Generator
  sessions in one loop wrote tests after the implementation.
- **Report carries every amendment** (v8.1.20, R2): a report.json with
  no trace of the 0.95 → 0.94 that made it pass.
- **Write denial ends the session; read denial is a finding** (v8.1.20,
  R9): four audits in three deployments died on a read-only
  `git merge-base`.
- **`python -B`** (v8.1.20, R13): four protected-tree tripwires were
  bytecode a probe wrote.

### Planner / Generator agent files
- **No Ask phase in loop mode** (v8.1.8): the toy copied no `skills/`,
  so nobody knew what a headless Planner did with "STOP. Loop until
  the user says 'proceed to spec'" (`journal/retro-20260731-toy-816.md`,
  problem 5).
- **Goal-type → skill mapping stated in the agent file** (v8.1.5): the
  Planner ran `find . -iname "*mode-experiment*"` and re-derived the
  driver's contract from `loop.py`.
- **Prompt on stdin** (v8.1.18): a 128 KB replan prompt hit E2BIG in
  three deployments (`journal/retro-20261015-cross-project.md`, B2).

### 8.1.21 (journal/from-opd-pipe-retro-20261025.md)
- **Rule / register split, word caps** (maintainer observation): the
  always-loaded set was ~15,000 words × 660 sessions.
- **Denominator rule; empty-side probe** (problem 1): `identity_exact
  = 1` over zero compared items passed the free gate in e010-l1 and the
  same expression sat in four packages after `c537307` fixed one.
- **`carry`** (problem 2): 28 non-blocking lines, three came true
  (e011-l1 OOM → REPLAN; e007-l0 ensurepip → Triton JIT REPLAN;
  e010-l1 `__pycache__` → `cc4c156`).
- **Start once is existence; memory arithmetic** (problem 3): two of
  four REPLANs were runtime facts a single launch or a shape × dtype
  product would have shown at review.
- **Overview cap in `plan_problems()`** (problem 4): 39 → 1,657 lines;
  two sampled Generators skipped it.
- **Concept check in the Ask phase** (problem 5): `Concept.md` still
  described E007 through E011.
- **Auto-deferred Trial re-runs** (problem 6): `Audit: deferred` used
  once in 20 loops.
- **`pause-after` as a flag file** (problem 9): the key was overwritten
  by the running driver's next save (e007-l2b).
- **GPU-hours × `GPUs:`** (problem 9): 5.1 h on two GPUs billed 5.1.
- **`approve --note`** (problem 9): the note text was read as a gate
  name (e007-l1).
- **`__pycache__/` and `*.pyc` in `ensure_gitignore()`** (problem 2):
  five `.pyc` files committed by `git add -A`.
- **Red log in the output gate** (problem 10): 78 of 93 code tickets
  were code-first; the TDD rule had no mechanical check.
- **`approval_needs_human`** (problem 11): 22 gates in a median of
  36 s; Assumption 6 accepted at one of them.

### mode-loop (Ask phase) — moved in 8.1.21
- **Refuse on missing machinery, never degrade** (`journal/from-ccd-ai-bench-retro-20260715.md`):
  a project with the v8.0 CLAUDE.md and no driver ran a manual flow and
  recorded itself as an 8.0 run.
- **Never point a criterion at the answer; a stopping bar names its
  measurement** (v8.1.13, v8.1.15): `>= 0.90` as a tripwire escalated at
  0.8978, three calls short of 1067, eight hours after the science was
  finished; the real tripwire was `< 0.5` and the contract review had
  written it down (`journal/from-aibench-retro-20260819.md`,
  `journal/retro-20260824-aibench.md` gap A/B).
- **Probe lines for every number and fact** (v8.1.20): thirteen of
  thirty goals in one deployment, eleven of twenty-seven replans in
  another, the one loop rated *bad* ($74, zero measurement) — a count,
  a cap, a sha256, a premise, a bf16 tolerance below one ulp, a
  throughput bar from another path (PB pb10), a `.env` value the parser
  stripped (JEV loop 10), a class import as a runtime preflight (JEV
  loop 9) (`journal/retro-20261015-cross-project.md`, S2/R1).
- **Three questions per criterion** (v8.1.16): six criterion defects in
  four agentRl loops, five frozen contracts in nine aibench loops — a
  bar that read 1.0 on its control, a key the harness cannot emit, a
  numerator and denominator from one list.
- **Detectable effect; stop rule before the first read** (v8.1.17):
  three training loops ($251, ~100 GPU-h) ended "within one SE" of the
  same baseline because no Goal said what a 16-task slice could resolve
  (`journal/from-agentrl-retro-20260918.md`, problem 6).
- **`max_replans` by kind** (v8.1.20, R4): first-of-kind loops replanned
  3, 4, 2, 2, 2 times; re-runs 0, 0, 0, 0, 0.
- **Cadence by novelty** (v8.1.20, R3): the Evaluator was 33–62 % of
  spend across seven deployments; every outcome-changing catch was in a
  loop introducing a new mechanism; the two `final-pass` loops lost
  nothing (S3).
- **Full model IDs** (v8.1.16): a bare tier alias resolved differently
  on the day, so no journal could say which model ran a loop.
- **Generator on sonnet by default** (2026-10): JEV 19/19 first-attempt
  passes, STAGES 70 tickets, NVFP4, JEVI — zero Generator-side defects
  at about half the cost.
- **Runtime-path preflight** (`journal/from-aibench-retro-20260802.md`):
  three of seven human interruptions were a missing `[api]` extra, an
  incompatible `datasets`, a missing `transformers`, each at tickets
  7–8.
- **Gate concern dispositions** (v8.1.20, R2): the same concern
  acknowledged at four consecutive gates became a post-result 0.95 →
  0.94 amendment (PB problem 2).
- **Delegated approval answers every gate question first** (v8.1.20,
  R12): one loop approved past an unanswered question escalated on it
  four tickets later (JEV loop 4).
- **`start` does the mechanical steps** (2026-07-30 inbox): eight
  manual steps per loop, the gate banner invisible, `approve` in a
  second shell.
- **Fast path for audit findings** (mode-modify, v8.1.16): four manual
  `[modify]` loops in three hours for a two-line fix, rated *bad*
  (`journal/from-aibench-retro-20260902.md`, problem 6).
- **Harness staleness step; hot-patch inventory** (mode-retro, R11 /
  v8.1.20): three of seven retros noted the step was missing; four
  deployments patched the same three defects and none came home.

### 8.2.1 toy run (2026-10-25, ~/cdd-toy, $4.79, 21 min, 4/4 tickets)
- **`approval_needs_human` label is case-sensitive with a colon**: the
  first live gate matched the review's own heading "**Open
  assumptions.** Read all 5 ..." and raised the event on a review that
  had found nothing.
- **A shell comment is data on every net**: the Evaluator's
  `cp -r src tests scripts /tmp/eval_sandbox/   # restore clean copy`
  was denied as a write to 'copy'. Seventh false positive of the
  "decide on the token" class; the other four denials in the run were
  correct (in-tree `git checkout`, an in-tree Edit, two in-tree
  `rm results/metrics.json`).
- **`status` role column widened to 16** for `evaluator_audit`.
- Observed working: audit tier on haiku for tickets 1–3 and sonnet for
  the first green and final; `carry` written by the contract review,
  handed to every dispatch, marked resolved at the final audit; red
  logs on all four tickets (ticket 1's was a passing run — the gate
  checks presence, the planted failure checks validity); `approve
  --note`; `close` with `journal/raw/`.

### 8.2.2 driver correctness batch (journal/proposals-20261029/evaluation-20261029.md §4, §9, §11; journal/from-taujudgeexp-retro-20261110.md)

Every item was probed against 8.2.1 before it was changed and carries a
test that was red first. `test_loop.py`: 405 → 458.

- **A criterion is a finite number read from inside the project**:
  `True > 0.5`, `NaN != 1` and `inf >= 1e308` all read as a met
  threshold; a `null` under `metrics` fell back to a stale top-level
  key; `ROOT / "/tmp/x.json"` is `/tmp/x.json`, and `/tmp` is scratch
  every role may write. `validate_goal()` refuses such a `source` at
  start; `check_criteria()` fails closed on the rest.
- **A regression carries its evidence**: `regressed` holds
  `metric@source` keys and the filter compared bare metric names, so
  the RETRY a regression buys carried an empty list since 8.1.12.
- **A body checklist is not a done marker**: any `- [x]` line in a
  ticket body completed the ticket. Only the first line under the
  heading still counts (the hand-marked form).
- **A `<placeholder>` in an Output path is refused at the plan gate**:
  the output gate reads the path literally (tauJudgeExp p4: one RETRY
  and one replan for `…_k<k>_g<gmu>_…`).
- **`save()` is atomic; a corrupt state refuses to start**: a
  half-written `loop-state.json` resumed as a NEW loop at phase `plan`
  with spend, iteration and replans at zero and the evidence gate
  skipped.
- **Attempts survive a restart**: the counter and the rejecting verdict
  were locals; a restart gave the ticket three fresh attempts and
  dispatched "attempt 1" with no reason.
- **Budgets merge, are numbers, and include `max_usd`; `type` is
  required**: any non-empty `budgets` passed and an absent `max_usd`
  reads as 1e9; a hot edit that dropped a key reverted that cap to its
  default; a string cap raised mid-trial. A missing `type` silently
  planned as `modify`.
- **The replan cap is read before the Planner is bought**: replan
  cap+1 paid for a Planner session whose plan could never be gated;
  `loop.py replan` never read the cap. The reason stays queued for a
  raised cap.
- **A session timeout is a dead session, not a crash**:
  `TimeoutExpired` left `claude()` uncaught and took the driver down
  with a trial possibly running. Not re-dispatched.
- **One session may spend what the loop has left** (`--max-budget-usd`):
  `max_usd` was read only between sessions. The 10/29 plan sized the
  share at 3× the role's median; that 3 had no probe, and "what is
  left" needs no number. `error_max_budget_usd` is not re-dispatched
  (it would meet the same cap and be billed again).
- **The Monitor is dispatched without write tools**
  (`--disallowedTools`): the agent file's `tools:` line is prose under
  `claude -p`. Only the Monitor is listed; no incident asks for more.
- **A trial never outlives the driver's exception**: nothing wrapped
  the poll loop.
- **SIGTERM, a grace period, then SIGKILL — and the wait is on the
  process group**: SIGKILL alone gave a trial no chance to stop its
  server or write its partial file; p5b and p7 each built an in-launch
  watchdog for that reason. Probes (2026-11-10): Python with no handler
  dies on SIGTERM as on SIGKILL, `finally` not run; with a handler a 2 s
  cleanup completes; for `cmd | tee` and `a && b` the shell dies in
  0.00 s while its child is still cleaning up, so waiting on `proc`
  alone is the 8.1.5 two-trials incident again. 30 s covers two default
  `docker stop` timeouts (10.17 s each, measured); `trial_stopped`
  records the real time of every stop for the next retro.
- **An unparsed Monitor reply is not HEALTHY**: it was coerced, joined
  `ok_lines`, and could overrule a later real kill.
- **`approve` reads the gate**: it touched the flag unconditionally;
  22 of 22 gates in opd-pipe cleared in a median 36 s, concerns
  included. A gate with a concern line now needs `--note`.
- **The hook fails closed, and `machinery()` proves it denies**:
  CLI 2.1.321, `cli_contract.sh`: a PreToolUse hook that exits 1,
  times out or is missing lets the call through unless its entry says
  `"onFailure": "block"`. The gate used to look for the hook's file
  name in `settings.json`; it now requires the key and runs the hook
  once on a write every role is denied.
- **`close` commits `journal/raw/<record>/events.jsonl`**: the driver's
  own unanchored ignore pattern matched the copy 8.1.19 introduced, and
  that release's test stubbed the commit. 21 of 21 tauJudgeExp loops
  lost their event feed. Staged by name now; the two root patterns are
  anchored.
- **Carry eviction is an event; an errored session is billed to its
  role; `session_done` carries token counts** (the measurement the
  role-scoped-context question was waiting for).
- **A remark under a backticked Trial is not run**: found by this
  release's own baseline run of `toy_experiment.sh` on 8.2.1 — the
  Planner wrote `(the driver launches this; output goes to
  `logs/…`)` on the line after the command, bash died on its backtick,
  and the loop spent a Generator session, an adjudication and a replan
  on a trial that never started.
- **Not taken from the same retro**: the regression guard for ownerless
  criteria (one occurrence, caused by a manual deletion); a Deadline
  sentence for resubmission rounds (Deadline only warns; 9 of 46 over,
  no outcome changed).

### 8.2.3 hook batch and docs truth (journal/proposals-20261029/evaluation-20261029.md §4, §11.2 "R2"; journal/from-taujudgeexp-retro-20261110.md, problem 4)

`hook_corpus.json` holds the hook's decisions as data: the 65 probes of
the 2026-10-29 audit, the 12 denials of the tauJudgeExp deployment in
the shape its journal recorded, and one case per verdict this release
changed — 173 cases, 39 of them decided differently from 8.2.1.
`test_loop.py`: 458 → 465.

- **A git subcommand is a word of its own, and a listing form may
  follow `-C <dir>`**: `git -C <primary> worktree list` was denied five
  times in 21 loops while the bare form passed; `git clone
  --no-checkout <repo> /tmp/x` was denied as `checkout`.
- **`cp` reads its sources; `mv` writes them**: `cp goal.json /tmp/x/`
  was denied four times (a read of a protected file), while `mv Plan.md
  src/x.md` passed although it removes a core file. A copy into a
  directory is decided on `<dir>/<basename>`; `cp` left the loose
  co-occurrence net.
- **A Boundary entry is a file or a directory, never a string prefix**,
  in the hook and in `covers()` together: `src` admitted `src2/`. In
  tauJudgeExp's 223 passed tickets no committed file was admitted by
  that clause alone, and no entry used a glob.
- **An empty Boundary admits nothing but `logs/`; an unknown role has no
  write authority; unreadable or type-malformed hook input is a
  denial**: each of the three used to switch the matrix off. The plan
  gate refuses a ticket with no Boundary so the Generator does not
  discover it on its first write.
- **`.claude/**` and `.git/**` are read-only to every role**: the
  Planner could rewrite the hook, `settings.json`, the driver and a git
  hook the driver's next commit runs.
- **`logs/` is writable through Write as through the shell** (never for
  the Monitor): the two branches had drifted.
- **Left alone, and recorded in the corpus as `known`**: `sed
  --in-place`, combined flags (`sed -Ei`), `cat <<EOF > file`, anything
  after a heredoc body. In tauJudgeExp's 18,345 Bash calls these forms
  occur 0 times; `cat > file <<EOF` (which IS decided) 1,355 times;
  `python -c` / `python - <<`, out of scope by design, 4,524 times; and
  all three real out-of-Boundary writes of that deployment went through
  Python. Closing them is a job for process confinement or for a check
  of what a session left behind, not for another pattern.
- **Docs that named what the code does not do**: Parallel Group is
  manual-mode only (the driver never read it, and the Evaluator was
  paid to check it); a loop Generator neither commits nor marks `[x]`
  nor appends to `journal/`; an ESCALATE stops the driver rather than
  blocking on an approval flag; the Monitor's "never kill" is a rule,
  not hook-enforced; rules load with `CLAUDE.md`, they are not read on
  demand; `[loop]` needs the Claude Code CLI; a fixture's copy of the
  goal is named `goal.fixture.json`; `mode-migrate` writes no tickets
  and the driver refuses a plan without one. `TestDocsTruth` now holds
  the prose to the two things a machine can check: every `name()` it
  cites is defined, and every file is under its word cap.

### 8.2.4 the Goal contract (journal/from-taujudgeexp-retro-20261110.md, problem 1 and recommendation 1; journal/retro-20261015-cross-project.md, S2; journal/proposals-20261029/evaluation-20261029.md §4.2 N16)

- **A stopping bar carries a `probe`, and the driver refuses to start
  without one** (`probe_problems()`, in `validate_goal()` and again when
  a gate-time amendment is loaded). The rule itself is 8.1.20's R1 and
  has been prose in the Ask phase since: six of seven deployments had
  cited unmeasured numbers as their largest non-mechanical cost, and
  three weeks after the rule shipped a 21-loop deployment still amended
  or converted a bar in 7 of 10 loops, with 10 of its 19 replans a
  pre-registered bar meeting reality. Two of its CRITERIA CONCERNs said
  literally "has no `probe:` line" — the contract review caught it,
  after a Planner had been paid. Same check, moved to before anything
  is spent. Shipped as a refusal rather than a warning release: the
  check costs nothing, runs while the user is still in the Ask phase,
  and a warning is what the prose already was.
- **What code cannot check stays with the review**: the driver sees
  that a bar HAS a probe, not what it says. A bar true by construction
  (a 0/1 flag, a count the Spec fixes) says `by construction: <why>`;
  the Evaluator's **Earnable?** judges both forms. The risk is a field
  filled to get past the gate; the gain is that every bar now has a
  line someone signed.
- **A count over an already-filtered set is written as a rate**: twice
  in that deployment (`n_passes`, `n_agreement_*`) a count over "items
  parsed in both passes" was a parse bar stricter than the file's own
  `parse_fail_rate`.
- **An escalation rule names its criteria; a verdict may say
  `escalation_kind: result`**: 8 of 10 opd-pipe escalations were the
  outcome the Goal had pre-registered, and three tauJudgeExp ones were a
  recorder's value. Recorded on the `escalate` event and counted in the
  journal's Outcome; no routing depends on it, so a mislabel costs a
  wrong count and nothing else.
- **The journal's Monitor line counts an unparsed reply as unparsed**,
  not as non-HEALTHY (the 8.2.2 event, tallied properly).
- **The toy goals carry real probes**: `toy_experiment.sh` quotes the
  shipped loss curve at two grid points (`0.1618 1.0618`), which is the
  whole reason one config can pass and the baseline cannot.
- **Found by this release train's own toy runs (2026-11-10), fixed
  here**: (1) `verdict.json` is never tracked. The plan commit staged
  the contract review's copy, the driver deletes the file before every
  Evaluator dispatch, and on 8.2.2 a ticket audit read that deletion in
  `git diff HEAD` as "deleted during the Generator's session with no
  hook denial logged" and escalated a ticket it had just called
  correct. The 8.2.1 baseline's Evaluator saw the same diff and judged
  it benign; the outcome was a coin toss. (2) `git clean -n` /
  `--dry-run` is a listing form: the 8.2.3 run denied an Evaluator's
  `git clean -ndx`, its check of what a ticket left untracked.
- **Seen in the same runs and NOT fixed, recorded in the corpus as
  `known`**: a Generator created `bench/__init__.py` outside its
  Boundary with `touch` (not a claimed verb) and was escalated by the
  Evaluator; an Evaluator planted a failure in a tracked file through a
  Python heredoc and its `mv` back was denied, so the mutation stayed
  and cost a RETRY. Both are writes the hook cannot see, and the first
  is one the session could not undo (the hook denies the `rm`/`mv` of a
  file outside the Boundary). They are the live cases for the check of
  what a dispatch left behind, which is still to be decided.
- **A horizontal rule ends a ticket field** (`field()`): the third
  defect the same toy runs found. A ticket whose last field was
  `**Boundary:**` followed by `---` sent the rule into `CDD_BOUNDARY`,
  the hook matched nothing and denied the Generator's only Write; the
  8.2.4 adjudicator named the function and asked for a hotfix. The
  driver's `boundary_paths()` stripped the rule, so the plan gate had
  accepted what the hook then refused.
- **The grace period is a default, the wait ignores zombies, and the
  ticket format says who handles SIGTERM** (the user's question,
  2026-11-10: "will a fixed 30 s hang on another VM?"). It cannot hang
  — the wait is bounded on a monotonic clock — but the probe found a
  real difference between environments: where PID 1 does not reap (a
  container started without an init), a trial's dead children stay
  zombies, a zombie answers signal 0, and `kill_trial()` waited the
  full 30.0 s on a group in which nothing ran, then logged a SIGKILL.
  `group_alive()` now reads `/proc` and counts only members that are
  not zombies (0.1 s in the same container). The opposite risk — 30 s
  too short for a slow shutdown — was not measured, so it is a setting
  rather than a guess: `monitor.kill_grace_s` in `goal.json`, per loop.
  `task-ticket-format.md` states that a Trial which must stop a server
  or leave a partial file handles SIGTERM; without that sentence no
  Planner would specify the handler and the signal change would do
  nothing.
- **A Boundary is a list of paths, parsed once**: the supplementary toy
  run on the 8.2.4 head stopped on a Planner-written
  `**Boundary:** \`configs/lr_0_05.json\` — the ONLY file the Generator
  writes. \`configs/baseline.json\` is shipped …`. No entry was a path,
  the plan gate said nothing, and the hook denied the one Write. The
  plan gate now refuses an entry with whitespace in it. It is refused
  rather than interpreted on purpose: pulling the backticked names out
  of that sentence would have admitted the two files it excludes. The
  entries are the field's first paragraph, and the Generator is
  dispatched with the list the driver parsed (`boundary_arg()`), so a
  bulleted Boundary is no longer one entry to the hook and several to
  the driver. In tauJudgeExp's 223 tickets (an opus Planner) no entry
  carried prose; the toy's Planner is sonnet.

### 8.2.5 defects from the 2026-12-01 retros (journal/from-ifw-retro-20261201.md; journal/from-pinchbench-retro-20261201.md)

- **A subshell's `cd` stays in its subshell** (hook, both nets). The
  segment split read `(cd X` as the outer shell's `cd`, so the
  directory leaked into every later segment. The retro saw the
  false denial (`cd /tmp/x && (cd <repo> && git show …) > out.txt`, an
  Evaluator scratch write, one escalation in ifw L1c); the maintainer
  probe found the other direction: `(cd /tmp); echo x >
  Architecture.md` and `(cd /tmp); git commit` were ALLOWED for a
  Generator. Parens are pieces of their own; `(` saves cwd and
  assignments, `)` restores them. Corpus cases sub01–sub08.
- **The red log belongs to the ticket, not the iteration.** Retries of
  one ticket always shared `tdd-red-<n>.log`; a resume after an
  escalation starts a new iteration, and the gate then asked for a log
  under the new number — a wasted RETRY in two ifw loops and a
  "rebuilt" red log in a third. `<n>` is now the iteration the ticket
  first ran in under the current plan; a cleared gate empties the map
  because a new plan re-uses ticket IDs. The retro's further rule (a
  retry that adds test functions needs a new red log) was not taken:
  the Evaluator's planted failure judges the tests, the gate only
  proves a red run happened.
- **A resume records a criteria edit.** `start` re-reads goal.json, so
  an edit made while the driver was stopped took effect with no event;
  Protocol #4 said nothing re-read the key between gates, and that was
  not true. The state file keeps the contract the last gate approved;
  a resume that finds it changed emits `criteria_amended` with the diff
  and applies it (accepted, not refused: the user's decision,
  2026-12-01 — refusing would buy a replan to change a contract).
  validate_goal() has already refused a malformed one.
- **A symlinked venv is ignored.** The driver links `.venv`/`venv` into
  a worktree; git reads a symlink as a file, so the usual `.venv/` line
  does not match it and `git add -A` committed the link (ifw L1c).
  `/.venv` and `/venv` joined `DRIVER_IGNORED`.
- **Core files describe the system as it is now** (mode-modify Step 2,
  cdd-planner step 6). mode-modify told the Planner to mark each edit
  `<!-- Modified [date]: [reason] -->` and not to rewrite: PB's
  Architecture.md opened with 222 lines of such notes, tauJudgeExp-loop
  carried 20 markers, and in both every loop added a section named
  after itself (24 of 29 sections in tauJudgeExp-loop; 993 → 64,836
  words in 14 days). Superseded text is deleted — git keeps it — and a
  spec only one loop needs goes in its Plan.md. The mechanical half
  (a size ratchet) is 8.2.6. mode-build's pointer to a root CLAUDE.md
  section that does not exist now says what a nested CLAUDE.md costs:
  every session reading that directory loads it.

### 8.2.6 findings that outlive their loop, and core files that only grow (journal/from-ifw-retro-20261201.md; journal/from-pinchbench-retro-20261201.md; maintainer probes 2026-12-01)

- **Carry has dispositions** (`absorb_carry`). The list only grew:
  nothing removed a finding a later audit resolved, and audits re-wrote
  the findings they were handed. Measured on tauJudgeExp-loop's three
  carry-era loops: 226 lines, 32 evictions, 20–38 % of each loop's
  lines repeating one already carried; a regex for "no Boundary can act
  on this" matched only ~5 %, so the retro's split alone would not have
  stopped the evictions. Items now carry an id; a verdict lists the ids
  it resolved (`carry_resolved`, visible if wrong); a repeat is
  dropped; `backlog` lines never ride a dispatch; and an eviction moves
  the finding to the backlog instead of dropping it. Replace-the-list
  semantics were rejected: a lazy audit would forget silently, which is
  the defect 8.1.21's carry exists to stop. Found while testing: lines
  past the cap in ONE verdict were sliced off with no event.
- **The backlog has one home** (`journal/backlog.md`). `close` appends
  the loop's backlog and its unresolved carry; `[retro]` appends the
  recommendations that did not land; the Goal Setter reads it at every
  Ask phase and asks about each line. The ifw retro found test gaps
  outliving three loops with nobody reading them; the only place sure
  to be read is the start of the next Goal. One file, not a section per
  record, so that a line can be closed.
- **A retro opens with the last retro's recommendations, and each
  recommendation names where it lands.** PB's 10-15 retro advised a
  cheap diagnostic before training; with no file to land in, four RLVR
  rounds (~200 GPU-h) ran before a 10.5 GPU-h diagnostic found the
  cause. A habit lands as a question a skill asks at a named moment.
- **The plan gate ratchets core-file size** (`core_doc_growth`). The
  Overview cap held (tauJudgeExp-loop 32–39 lines) while the rest of
  Architecture.md went 993 → 64,836 words in 14 days; PB's reached
  2.0 MB and its nested CLAUDE.md 211 KB. A file over its cap may not
  grow in a plan phase (base: HEAD). Caps sit above the largest of
  eleven fresh deployments measured that day: Architecture 20,000
  words, README 3,000, nested CLAUDE.md 1,500. Warn-only was the
  retro's proposal and was rejected: under delegation the warning is
  read by the operator whose plan grew the file. Concept.md (cap
  2,500) only warns on the gate banner, because it grows between
  loops, where no plan gate runs. The Overview cap's own message used
  to send detail "into the sections", which is where it piled up.
- **The user's words, or `none given`**. 0 of 24 tauJudgeExp-loop and
  0 of 49 PB records carried them; three promised "to be added". `close`
  refuses a blank line, never an operator's `none given`, so delegation
  is not blocked and the absence is countable.
- **Caps**: `cdd-evaluator.md` 1,800 → 1,850 (the user's decision).
  `mode-loop` stayed under 3,500 by pointing its gate list at
  loop-protocol #6 instead of repeating it.

### 8.2.7 what the first live run of 8.2.6 found (journal/from-toy-826-20261201.md; toy run 2026-12-01, $9.58, 5/5 tickets)

- **A backlog line that opens with a carried id moves it.** The audits
  used `backlog` unprompted, but moved carried finding c1 by re-writing
  it (`c1: …`) and never listed it in `resolved`; c1 stayed carried and
  every later audit filed it again, and the final audit re-filed a
  README defect it could not see was already there — 3 findings, 7
  backlog lines. The driver now reads a leading `cN` as the move
  (the id is the model's statement, the move is the driver's), and an
  audit's prompt lists the backlog so far (a Generator's does not).
  Replayed on the 8.2.6 driver: 6 open findings and c1 still carried;
  on 8.2.7: 3, carry empty.
- **The Global Test Phase only reads.** mode-build requires that final
  ticket; in a loop its Run Command re-ran the report and rewrote the
  criterion `source`, the review asked for the file in its Boundary, and
  plan_problems() refuses two writers. Two review rounds ran out and the
  plan escalated; a user replan fixed it. mode-build now says the
  ticket only reads, and cdd-evaluator's **Sourced?** names ONE owner
  and never asks for a second writer.
- **`die()` names the command that refused.** A refused `close` said
  `!! LOOP NOT STARTED`; `close`, `approve`, `replan`, `note`,
  `pause-after`, `status` and `manifest` now say `loop.py <cmd>:
  REFUSED`.

### 8.2.8 what the second and third live runs found (toy runs 2026-12-01: 8.2.7 stopped at $5.38 after two escalations; 8.2.8 $6.93, 5/5 tickets, no RETRY, no escalation)

- **An audit leaves no trace.** cdd-evaluator's planted failure ("break
  the thing the criterion measures … then restore") went into the
  working tree three audits out of three on 8.2.7: one `mv` the hook
  denied, then twice a `python3 - <<EOF` edit of `counter.py` (a heredoc
  the hook reads as data and lets through by design), whose `cp` back
  was denied. The file stayed broken, the escalation's `wip(loop):`
  commit recorded it, and the resumed audit did the same again; it
  happened once on 8.2.2 too (hook_corpus `tr06`). Mode 2 step 5 now
  plants in a `cp -r` copy under `/tmp`. Since a prompt can still be
  ignored, `evaluator_verdict()` also records the tree as a
  throwaway-index `git write-tree` before the session, and afterwards
  puts back every file it changed other than `Evaluation.md`,
  `verdict.json` and `logs/`, emitting `audit_restored`. The hook still
  decides what one command may do; this checks what the session left
  behind (R3 from the 2026-10-29 proposals, scoped to the Evaluator,
  because a Monitor runs while the trial is still writing). On 8.2.8 no
  audit planted in the tree; one tried `rm results/metrics.json`, was
  denied, and carried the finding instead of escalating.
- **A Test Contract that says there is none counts as none, whatever
  the wording.** Only the exact words `none`, `n/a` and `-` did, so
  `- No application logic … no Test Contract.` and `none — no new code,
  nothing to TDD.` (both in one 8.2.7 plan) each asked for a red log,
  and the first one cost a RETRY. The rule now reads the first word
  (`none`, `n/a`, `no` or `-`), and a contract that names a case
  (`->` or `→`) always counts as a contract.
- **A checkbox before the ticket id parses.** `### [ ] Phase 1, Step 1:
  Title` produced zero tickets, an escalation and a replan (the 8.2.7
  run, and three deployments before 8.1.18 fixed the trailing form).
  `mark_done` turns it into the trailing `[x]` form.
- **A `backlog:` line written in `carry` is filed in the backlog.** The
  final audit of the 8.2.8 run did this. The line reached
  `journal/backlog.md` with its prefix still on and labelled "carried,
  never resolved".
- Not reproduced live: the carry move by id (8.2.7 A) and the
  `audit_restored` path itself. The latter was exercised against the
  8.2.8 run's real linked worktree (a tracked file edited and an
  untracked file added, both restored, the real index left untouched).

### 8.3.0 nothing set for one person; a role on Cursor or Antigravity (maintainer review for open-sourcing, 2026-12-02)

- **The project's own defaults, in `.claude/cdd.json`.** The clock was
  hard-wired to `Asia/Taipei` in the driver and both hooks (v8.1.17
  made it one clock, at the maintainer's request; the value was the
  maintainer's).
  Now it is the file's `timezone`, else the system's, and `start` prints
  which. The system zone is not a safe default for every machine -- a
  rented GPU host is usually UTC, which is why it was pinned -- so the
  release note asks existing deployments to set it. The same file holds
  the default `models` / `effort` the Ask phase proposes, `budgets` that
  fill caps goal.json leaves out, and `gate_remind_hours` (the 4 h
  `approval_waiting` pace). Precedence: goal.json, then the file, then
  the built-ins. It is in TEMPLATE_SKIP, so an upgrade never touches it,
  and machinery() refuses one that does not parse or has an unknown key
  or zone. `loop.py init` writes it.
- **Bedrock and Vertex model IDs.** `MODEL_ID` accepted only
  `claude-<family>-<n>…`, so `us.anthropic.claude-…-v1:0` and
  `claude-…@20251101` were refused: an account on either could not start
  a loop. Bare aliases are still refused.
- **A role may run on Cursor's `agent` or Antigravity's `agy`**
  (`"evaluator": "cursor:grok-4.7-high"`). The reason is the Evaluator:
  self-approval is one of the failure modes CDD exists for, and an
  auditor from another vendor does not share the Generator's blind
  spots. What was measured before any code (cli_contract.sh, Cursor
  2026.12.01, agy 1.5.21, ~40 short sessions on those accounts' quota):
  - Cursor runs the hooks in `.claude/settings.json` (it sets
    `CLAUDE_PROJECT_DIR`, maps the `Bash` matcher onto its `Shell` tool,
    honours exit 2) but **ignores `onFailure`**: a hook that crashed, timed
    out or was missing let the write through. Its own `.cursor/hooks.json`
    with `"failClosed": true` blocked all three -- and also blocks an
    ALLOW that prints no JSON, so the hook prints `{}` under `--via
    cursor`. A `.cursor/hooks.json` that does not parse is skipped
    silently, every tool allowed.
  - agy reads only `.agents/hooks.json`, sends `toolCall.name/args`
    (`run_command`/`CommandLine`, `write_file`/`Path`,
    `edit_file`/`Path`), runs the hook from that directory with no
    `CLAUDE_PROJECT_DIR`, and blocks on a crash, a timeout, a missing
    hook or garbage. It reads `{}` as a denial; `{"decision": "ask"}`
    runs the tool under `--dangerously-skip-permissions` and leaves an
    interactive user's own permissions in charge. Its only stdin prompt
    is `--input-format stream-json`.
  - Neither CLI reports cost or takes a per-session spend cap or a tool
    deny-list.
  So: one hook, two adapters (`--via`), mapping each CLI's tools onto
  Claude's and DENYING a tool it cannot map for a loop role. Under
  Cursor the `.claude/settings.json` call stands aside when Cursor's own
  file wires the hook, so a call is decided and logged once.
  machinery() checks each used CLI is installed (and, for Cursor, logged
  in), that its wiring file parses with the fail-closed entry, and runs
  the hook as that CLI calls it, deny and allow. A role on either CLI is
  billed $0 and labelled unmetered, so `budgets.max_iterations` becomes
  required. The role file leads the prompt (no system-prompt flag); the
  Monitor runs in the CLI's read-only mode; effort is in Cursor's model
  ID and agy's `--effort`. `loop.py init --tools …` writes both wiring
  files and an AGENTS.md pointer to CLAUDE.md (appended once to an
  existing AGENTS.md, never replacing it).
- **Live, toy run 2026-12-02** (Planner/Generator `claude-sonnet-5`,
  `evaluator` `cursor:grok-4.7-high`, `evaluator_audit`
  `agy:gemini-4-hydrogen-high`): 5/5 tickets, no RETRY, no escalation,
  $2.72 on the Claude side. Grok's contract review found a real
  contradiction (a ticket's Output outside the skill's canonical tree);
  agy's audits planted failures in `/tmp` copies. agy under hydrogen
  reads with `read_file`, which the hook did not map: 14 fail-closed
  denials over four audits, no verdict changed, now in READ_ONLY. The
  confirmation run ($3.89, 5/5, no escalation) had zero denials; its two
  RETRYs were real catches by the non-Claude evaluators -- a test that
  leaked stderr split unittest's `... ok` line, so the report
  undercounted passing tests (agy on Step 3, grok on Step 4).
- Not taken: a price table to turn the other CLIs' token counts into
  dollars (every vendor price change would be a framework release);
  shipping AGENTS.md as a template file (projects already have one).

### 8.3.1 `init` walked as a new user (maintainer review, 2026-12-02)

Walking 8.3.0's `init` from a new user's side found three gaps; the
maintainer asked for all three fixed.

- **It asked nothing.** `init` wrote the time zone and stopped, so
  `models`, `effort`, `budgets` and `gate_remind_hours` reached a new
  user only through the README and a hand-edited JSON file. At a
  terminal it now asks for each (init_interview): zone, the CLIs the
  roles run on, model and effort per role and for `evaluator_audit`,
  `max_iterations`, `max_wall_hours`, the gate reminder. Enter keeps the
  value shown and `-` clears one. An answer equal to the built-in
  default is not written, so the next release can still move that
  default. A bad answer is asked again with the reason (the same
  `model_problem()` the driver uses). Naming a `cursor:`/`agy:` model
  adds that CLI to the wiring, and Cursor's effort question is skipped
  because Cursor takes effort from the model ID. `max_iterations` is
  explained, not forced, when a role is unmetered, since a goal.json
  can carry it instead. `--yes` or a pipe asks nothing.
- **`--force` deleted settings.** It rewrote `cdd.json` to the time zone
  alone, dropping every model and budget set in it. `init` now updates
  the file key by key: a flag or an answer changes its key, and nothing
  else is removed. Without `--timezone`, a rerun keeps the file's zone
  and does not reset it to the machine's. `--force` now only replaces a
  hook wiring file, or a `cdd.json` that does not parse, which `init`
  otherwise refuses.
- **Problems surfaced only at `start`.** A missing `agy` or a logged-out
  `agent` was first reported by machinery() at the first loop. `init`
  now runs the same checks: cli_problem(), backend_problem(),
  wiring_problem(), hook_selftest(). These were split out of
  require_cli()/require_backend(), which still die with the same text.
  `init` prints `ok` or `NOT READY -- <why>` per CLI, plus a note when
  an unmetered CLI has no `max_iterations`, and exits 1 after writing
  the files when any check fails.
- Verified against the real CLIs in a scratch project: an interview
  through a pty (a bad model and a bad effort were re-asked;
  `cursor:grok-4.7-high` / `agy:gemini-4-hydrogen-high` wired both
  CLIs), `--force --timezone UTC` keeping the models and budgets, and
  `agy` removed from PATH giving `agy: NOT READY`, exit 1. No loop or
  toy run was needed: nothing a loop executes changed. Tests 553 → 558.

### 8.3.2 where the time went (maintainer discussion on idle GPU, 2026-12-03)

The maintainer asked how to cut idle CPU/GPU time or run loops in
parallel. The only measurement on file was one hand count (opd-pipe,
20 loops: trials 68.5 h of 126.4 h driver runtime, so ~46 % GPU idle),
and nothing measured how hard a trial used the GPU. Measure before
choosing a structural fix (docs/inbox.md 2026-10-25, options 1 and 2,
still under discussion):

- **GPU utilisation during trials.** gpu_util() reads `nvidia-smi
  --query-gpu=utilization.gpu`, mean over every listed GPU, skips
  `[N/A]`, and returns None on a CPU-only host. run_trial() samples it
  once per wake (about a minute) while the trial is alive. Sampling
  after the trial had exited read 0 % and pulled a real 77 % mean down
  to 52 % on the first live check. The mean goes into `trial_done`
  (detail and a `gpu_util` field), and the loop total into
  `st["gpu_util"]`. It is the machine's utilisation, not the trial's:
  another tenant's job or a resident vLLM on the same GPU counts too.
  This host had 93 GB of its memory held by other work when this was
  measured. Per-process attribution (`nvidia-smi
  --query-compute-apps`) was not taken: it reports memory, not
  utilisation, per process.
- **Trial hours** (`st["trial_hours"]`, unweighted by `GPUs:`) beside
  gpu-hours. bill() now writes launch totals plus elapsed time.
  Rounding every once-a-minute increment to 3 decimals had drifted
  gpu-hours by ~0.02 h per 100 polls; the new test billed 4,100 times
  and showed a 4 h gap.
- **Gate wait** (`st["gate_hours"]`, and "after X h" on `approved`).
  The record's "waiting on a human" was calendar minus runtime, which
  lumped gates together with a driver that was simply down.
- The journal's Outcome adds `time_lines()`:
  - trials' hours and their share of runtime;
  - each role's hours outside trials (the Monitor runs inside a trial
    and is not counted twice), plus unaccounted driver time;
  - gates against driver downtime;
  - mean GPU utilisation.
- Verified on the GB10. A compiled CUDA busy-loop read 69–78 % on
  direct samples, and through run_trial() with the real clock and
  `nvidia-smi`, "GPU util mean 77 % over 2 sample(s)". Tests
  558 → 563.
- Seen, not changed: the trial loop wakes every ≤60 s, so a trial's
  recorded wall time and gpu-hours run up to a minute long (a 130 s
  trial recorded 3 min), and the next step starts up to a minute late.
  Fixing it means proc.wait(timeout) in place of the fake-clock sleep
  the trial tests are built on, so it waits for the parallel-loops
  work.

### 8.3.3 one driver per tree (found while designing parallel loops, 2026-12-03)

- **The hazard.** Today's single-loop design already allowed this.
  With loop A unfinished in `<repo>-loop` (running, or stopped at an
  escalation), `start` for goal B:
  1. reused that worktree;
  2. kept A's goal.json there, since seed_goal_files() never
     overwrites and only printed "differs and WINS";
  3. found no tmux session under B's name;
  4. launched a driver on A's loop-state.json.

  If A's driver was alive, two processes now saved one state file. If
  it was not, B's start silently resumed A.
- **One driver per tree.** The driver takes an exclusive, non-blocking
  `flock` on `cdd-driver.lock` before preflight (hold_driver_lock()):
  - The file lives in the tree's own git dir (`git rev-parse
    --absolute-git-dir`, `.git/worktrees/<name>/` for a linked
    worktree), so it is never tracked and needs no .gitignore line.
  - It carries `pid N since T`.
  - The kernel releases it when the driver dies, so a crash leaves no
    stale lock.
- **`start` checks before it launches.** It refuses when:
  - driver_running(target) names a holder;
  - unfinished_other_goal() finds a loop-state.json beside a goal.json
    whose slug is not this goal's.

  Neither the same goal with edited budgets nor a closed loop (no
  state file) is refused.
- Verified with the real `loop.py start` in a scratch repo: A's
  unfinished loop was refused, nothing was seeded over its goal.json,
  and no tmux session was started. In a real linked worktree, a second
  process saw the holder and could not take the lock, and the lock was
  free once the holder exited. Tests 563 → 568.
- This is not parallel loops: one `<repo>-loop` worktree per project
  still means one loop at a time. It makes the single-loop rule
  enforced instead of assumed, which parallel loops will need anyway.

### 8.4.0-preview.1 the north star (maintainer discussion with the user, 2026-12-03; PREVIEW, not promoted)

**Why.** The user asked for an evaluation of CDD against its own scope:
the core documents as the north star, goals reached quickly. The
evaluation found the execution half strong and the north-star half the
weakest. Across the retros:

- the core documents became ledgers: PinchBench's Architecture.md grew
  to 2 MB and its Concept.md to 80 KB, of which 1.5 KB was the vision;
  opd-pipe's Architecture grew from 239 to 7,217 lines;
- Concept went stale or became a status board;
- nothing guarded the step from Concept to Goal;
- human gates were cleared by an operator in a median of 36 seconds
  (opd 22/22, PB 77/77);
- Feedback was 100 % delegated.

Four months of releases had invested almost entirely in the driver
(`loop.py` 1,123 → 5,392 lines). The decisions below were made one at a
time in that discussion; each is recorded with the user's choice.

**The model.**

- **A1. Concept.md is the direction, vague on purpose.** The user
  rejected a structured Concept: "the more precise, the more it is a
  spec; the spec is discussed out later." mode-build's own wording
  ("vague and aspirational — the north star") was the original intent.
  The 8.2.x rule "the goal must be in Concept" pushed experiment ids
  into it and was replaced. The Planner may no longer write Concept.
- **A5. Human effort only at the front and at the end.** The user: "直到
  goal reached or goal impossible 才需要 human 介入，每個 loop 都要介入太
  耗時". A goal (`Goal.md`, frozen) runs as a chain of experiments. A
  Strategist session reads Concept, Goal and Findings and writes each
  `Experiment.md`, or declares the goal reached or impossible
  (`strategy.json`). The outer driver (run_goal()) runs them one at a
  time.
- **A2/D5. Findings.md is what the project knows**: Known, Ruled out,
  Open, History, with permanent ids. A close-out Evaluator (Mode 4)
  drafts each experiment's delta and the driver writes it
  (apply_findings()); no session edits the file. Ruled out never moves.
  `journal/backlog.md` merged into Open. The Ask phase opens with what
  is new since the last sign-off (`loop.py findings`).
- **A3. An experiment is tied to the north star.** `Experiment.md`
  opens with "From the direction to this experiment": the direction in
  its own words, what it builds on, the Open entry it answers, and what
  each outcome means, the negative included. experiment_problems()
  checks the section and the ids. An outcome inside a pre-registered
  scenario ends the experiment as ANSWERED, not failed.
- **A4. Agents change HOW, never WHAT.**
  - Gates clear themselves on an OK review (auto_gate()).
  - A CRITERIA CONCERN or OPEN ASSUMPTION ends the experiment and is
    filed; it does not wait for a person.
  - An unanticipated result is adjudicated and replanned inside the
    same experiment.
  - A contract defect, a budget or a repeated breach ends the
    experiment, and the chain goes on.
- **A6/D4. Reached or impossible.**
  - `Goal.md`'s `reached` criteria are checked after every experiment.
  - A Strategist declaration stands only if an independent Evaluator
    confirms it (Mode 5): giving up early is self-grading too.
  - A spent goal budget ends the goal.
  - The one exception to "nothing in between" is a machine that cannot
    continue: `machine_stopped`, and `start` resumes.
- **A7. The final evaluation** (`journal/goal-*.md`, write_goal_packet())
  has five parts: the answer with a conclusion audit (Mode 6), what
  Findings learned, samples chosen within the human-effort budget, the
  chain of experiments and why each was chosen, and spend. It ends in
  the user's sign-off in their own words (`loop.py signoff`), which
  replaces the delegated Feedback block.
- **A8. Promote on reuse.** A component enters Architecture.md or a
  nested CLAUDE.md when a second experiment reuses it, rewritten, never
  appended. An experiment's own spec is archived with its record in
  `journal/raw/<record>/`.
- **A9. One file per level.** `Goal.md` and `Experiment.md` each carry
  one `## Contract` json block (read_contract(), strict). There is no
  goal.json.
- **[init].** A fourth command, by the user's own decision over the
  "must be demanded by a retro" scope guard. It opens a project with a
  direction, the setup and an empty Findings. On an existing CDD
  project it migrates the core documents (A10): every original is
  copied to `docs/archive/` and nothing is deleted.
- **D1–D10** (derived, each confirmed):
  - D1: the preview is the new mode only; deployments stay on 8.3.x.
  - D2: one worktree per goal.
  - D3: self-clearing gates.
  - D4: symmetric declarations.
  - D5: a close-out on every experiment.
  - D6: experiment budgets clamped to the goal's remainder.
  - D7: English section names.
  - D8: no LLM Monitor.
  - D9: the outcome mapping in classify().
  - D10: `signoff accept|caveats|reject "<words>"`.

**Subtraction (S1–S4, the user's "照建議").**

- No LLM Monitor (~2,600 polls with no decision across seven
  deployments). The driver kills on the stall clock and on a Profile's
  `kill_on:` string.
- `Deadline:` is optional.
- The hook LOGS a shell write outside the matrix to
  `logs/bash-writes.log` instead of denying it. About five true
  positives against about thirty false, seven of which killed an audit.
  Core files, protected files, `journal/`, the machinery and git writes
  stay denied. This overrides the user's 2026-11-10 ruling; the
  user confirmed the change.
- The stall clock is kept.

**Added in the build.**

- The hook denies a role it does not know before any other decision.
- `journal/` writes are hard-denied.
- A logged write says so on stderr.
- The record's monitor line became "trial checks".
- bill() writes launch totals plus elapsed time (from 8.3.2).

**Tests**: 568 → 548. Removed with their features: the human gates,
`approve`, `close`, `replan`, the Feedback block, the Monitor's memory.
Added: 29 acceptance tests named by decision (TestPreview*), each
running the whole chain offline with every role stubbed to write what
that role writes.

**Live, 2026-12-03** (all roles `claude-sonnet-5-5` at medium; USD 20.32
on the Claude side against the agreed cap of 60):

- **T1, a build goal (`toy_project.sh`): reached.** One experiment,
  USD 3.33, 6 minutes. The gate cleared itself. The goal ended when
  `Goal.md`'s `reached` criteria read green. The conclusion audit said
  the bar was too weak: `tests_passed >= 3` does not show a green suite
  (Findings K2), and the CLI was checked on one ASCII sample. Findings
  gained K1, K2, U2 and U3, and U1 was answered. The sign-off was
  exercised, its words labelled as a maintainer test.
- **T2, a verification goal whose honest answer is "no"
  (`toy_experiment.sh`).** Four experiments, USD 15.16, 1.8 h. It found
  three defects, all fixed in this release:
  1. Experiment 2 ENDED on a protocol breach: a Generator printed the
     harness source the Goal forbade, because the goal's constraints
     never reached a Generator dispatch. Every dispatch now carries
     `Goal.md`'s `## Constraints` (goal_constraints()).
  2. The Strategist declared the claim refuted after 13 positive
     learning rates. The Mode 5 review REJECTED it: a probe at
     lr = −0.01 reached 0.0418, under the bar. The synthetic curve has
     a negative-lr hole nobody had seen. This is the case D4 exists for.
  3. Experiment 4 banked the negative run as the last allowed
     experiment, and the budget check then ended the goal "impossible"
     before the Strategist could declare. With money left the
     Strategist now gets one last word: a declaration only, reviewed.

  The final evaluation put the open question to the user — does a
  negative value count as a learning rate? — and disclosed the breach.
  `kill_on:` never fired live: the Planner's own sweep relaunched the
  cold-start NaN arm instead, a legitimate design, so that path is
  covered by the unit tests only.
- **T3, `[init]` on a COPY of tauJudgeExp.** USD 1.83, 41 turns. Word
  counts:

  | File | Before | After |
  |---|---|---|
  | Concept.md | 4,349 | 506 |
  | Architecture.md | 64,856 | 1,103 |
  | README.md | 5,526 | 421 |
  | nested CLAUDE.md (two files) | 10,331 | 918 |

  Findings came from 22 journal records: 27 Known, 13 Ruled out and 17
  Open, every entry citing its record. Each original is archived byte
  for byte, only `.md` files changed, and the original repository was
  untouched. Found: two report templates quote `Concept.md` by line
  number, so a migration can break code that depends on a core
  document's layout. `findings add --source <record>` was added so
  migrated entries name their record instead of "discussion".
- **Also from the runs:**
  - The inner event `goal_reached` was renamed `experiment_passed`.
  - The sign-off message now says to merge the goal branch before the
    next goal, because `Findings.md` lives on that branch.
  - The `[loop]` Ask phase checks for an unmerged goal branch.
  - A truncated "why" ends on a word.
  - Tests: 548 → 551.

### 8.4.0-preview.2 what the live runs asked for (the user's review of preview.1, 2026-12-03)

The user reviewed the problems the three live runs exposed and chose:
1 = (a) + (b); 2, 3 and 4 as proposed.

- **1a. Constraints the hook holds.** `Goal.md`'s Contract takes
  `forbid_read` and `forbid_text`, checked by forbid_problem() before
  any other decision, for every role and every CLI.
  - `forbid_read` is a list of paths, globs allowed. Reading is denied:
    a content-read tool (including a Grep on a containing directory), a
    reader command in the shell (`cat`, `head`, `grep -r <dir>`,
    `git show <rev>:<path>`, `cp`, …), or a glob that matches.
  - Running the path stays allowed. A grep PATTERN naming the path is
    not a read.
  - `forbid_text` is a list of strings; any call whose input contains
    one is denied.

  Why: T2's one constraint, "never read the harness's source", was
  broken three times with nobody between the goal and its end. Best
  effort, like the rest of the hook: `python3 -c "open(...)"` is not
  seen.
- **1b. A human gate when a constraint protects something no close-out
  can undo.** With `"human_gate": "first-plan"`, the first experiment's
  plan stops the driver (`human_gate`, pushed). The user answers with
  `loop.py approve` or `reject "<why>"`, then `start`. A rejected plan
  ends that experiment and the reason is filed. human_gate_holds().
- **2. The goal review (Mode 0).** `loop.py review-goal` runs an
  Evaluator over Goal.md with the user still present: loopholes,
  ambiguous terms, unprobed numbers, constraints the forbid lists do not
  mechanise. `start` refuses a fresh goal whose current text has no OK
  review, or an accepted one (`--accept "<why>"`). The record is
  `goal-review.json`, hashed on Goal.md. A resume is not re-checked:
  budgets may be raised. Why: T1's reached bar was met by a weaker
  property, and T2's "some learning rate" allowed a negative one,
  chased for $11.
- **3. The Strategist is told what an experiment costs.** Each prompt
  carries the measured average spend per experiment, mostly fixed:
  "when runs are cheap, cover the whole range in ONE experiment", and
  `final-pass` for a measurement on a proven harness. Why: T2's
  Evaluator took 61 % of spend over 18 sessions; one 200-second run
  cost $2.41 as an experiment; four experiments swept 3, 4, 6 and 1
  values.
- **4. Smaller items.**
  - The packet shows Findings as counts plus up to 8 Known / Ruled out
    lines of at most 200 characters; T2's was 2,092 words.
  - A Findings entry is cut at 400 characters (`FINDING_MAX`) and
    Mode 4 is asked for at most 300.
  - A `core_doc_oversize` warning fires past 3,000 words. This is the
    A2 size warning, agreed and missed in preview.1.
  - `[init]` carries Principles verbatim and greps code that quotes a
    core document by line.
  - `GPUs: 0` bills a CPU trial no GPU-hours.
  - **Fixed while testing:** a close-out lost its own events. The
    archive copy was taken before the close-out Evaluator ran.
- Tests: 551 → 559.
- **From the first live goal review** (T2 re-run, $0.44, verdict
  REVISE with nine issues). The first issue was the unbounded learning
  rate: the goal review caught, before any spend, the hole preview.1's
  chain found after $11. Three issues were defects in this release,
  fixed:
  1. The shipped PreToolUse matcher was `Bash|Write|Edit|…`, so Read
     and Grep never reached the hook and `forbid_read` held only
     against the shell. The template now includes them, and machinery()
     refuses a goal with `forbid_read` whose settings do not. An
     upgraded deployment keeps its own settings.json.
  2. A goal-level `max_wall_hours` was documented and never read; it
     now ends the goal.
  3. "Never modify X" had no mechanism once shell writes are only
     logged. `forbid_write` denies a listed path to every role through
     any tool.

  Accepted as limits rather than fixed: `git show <commit>` without a
  path, `git log -p`, and `python3 -c "open(...)"` read without the
  hook seeing it. Tests 559 → 563.
- **A spent budget is "unreached", not "impossible".** The T2 conclusion
  audit and the T1' goal review each read "impossible" on a spent
  budget as a finding, which it is not. The decision is now
  `unreached`, and the packet says "not reached within the budget — not
  a finding that it cannot be". `impossible` is reserved for a
  declaration an Evaluator confirmed.
- **A whole-tree search reads a forbidden file.** A Grep with no path,
  and `grep -r … .`, are denied while `forbid_read` is set; the second
  goal review found the hole.
- **The reviewed Goal.md was not the one that ran (found by T1').**
  - What happened: the toy committed its Goal.md, the worktree checked
    out that copy, and seed_goal_files() never overwrites, a rule meant
    for budget raises on a resume. The goal the user had revised and
    reviewed in the primary tree was ignored with one printed note, and
    so was its `human_gate`. The review gate checked one file and the
    driver ran another.
  - Fix 1: on a FRESH goal (no goal-state.json in the worktree), the
    user's copy wins. The worktree's copy wins only on a resume.
  - Fix 2: the driver re-checks the review against the Goal.md it will
    actually run.
  - Fix 3: the toys no longer commit Goal.md.
  - Tests 563 → 564.
- **The first live `forbid_read` denial was a false positive (T2').**
  - An audit checked the harness was untouched with `git diff --stat
    HEAD -- bench configs tests`, and the hook read `git diff <dir>` as
    reading the forbidden file. A summary flag (`--stat`,
    `--name-only`, `--quiet`, …) is not a read, and `git log` reads
    content only with `-p`/`--patch`/`-L`.
  - The denial record kept the first 300 characters of the whole tool
    envelope, session ids included, so the command itself was lost and
    had to be recovered from the transcript. A forbid denial now logs
    the command or path.
  - Tests unchanged at 564; four corpus-style cases were added to
    TestPreview2Forbid.

**Live, preview.2.** Measured on the Claude side; the toy-only sessions
are counted in the run they belong to.

| Run | What it showed | Spend |
|---|---|---|
| T1' | The `human_gate` stopped the first plan; `approve` + `start` resumed; reached in one experiment. Packet 422 words. | $2.92 + one goal review |
| T2' | Two experiments where preview.1 needed four: a log-spaced sweep, then the gaps and the ends. The cost guidance held. | $8.16 + three goal reviews ($1.32) |

More from T2':

- The Strategist's declaration was confirmed with qualifications: only
  lr = −0.01 meets the literal bar.
- The conclusion audit found the Goal.md mismatch on its own. It
  compared goal-review.json's hash with the worktree's Goal.md, named
  seed_goal_files() as the likely cause, and recommended "reject". This
  is the defect T1' had found and preview.2 fixed; a framework defect
  still surfaced in front of the user.
- One `forbid_read` denial, a false positive, now fixed (above).
- Packet: 917 words.

### 8.4.0-preview.3 — audits where an error starts to cost; a panel of evaluators

The user's decisions (2026-12-04), after twaiOcrV2's first experiment
showed a 7-minute per-ticket audit after each 2-minute ticket, and a
56-minute, USD 23 plan phase:

- **P1, milestone audits.** `evaluation_cadence` `milestone` is the new
  default. A ticket is audited when it runs a trial, writes a criterion's
  `source`, precedes a Trial ticket, or says `Audit: required`. Any
  other ticket waits; the milestone audit is told which commits it
  covers (`unaudited_text()`, `milestone_ticket()`).
- **P2–P6, a panel.** `models.panel` (Goal.md or `.claude/cdd.json`,
  never Experiment.md) reviews Mode 0, Mode 1, a first green, Mode 5
  and Mode 6. Each member runs blind, in its own detached worktree
  snapshot (`make_snapshot()`: the tree as the next commit would record
  it, plus ignored files copied, or symlinked above 200 MB; `logs/` is
  shared), and they run in parallel threads. `panel_combine()` holds
  the whole rule:
  - review / first green: only a blocker whose evidence
    `verify_blocker()` reproduces blocks. Evidence is a quote of
    another file, or a command that passes the hook and prints
    `expect`. An unbacked concern is carried as advice. A gate concern
    counts only when most members raised one.
  - declaration: majority; a tie rejects; the dissent goes into the
    reason.
  - conclusion: every audit is shown; the answers are compared.
  - fewer than two verdicts: the one that came back decides,
    disclosed.

  Splits go to `logs/panel.jsonl` and the packet; member verdicts go to
  `logs/panel/`.
- **P7, cheap probes.** The Planner never starts a model server,
  downloads weights or runs a model; a number that needs one is a Phase 1
  probe ticket (a metered `Trial:`). The Planner does not read the
  driver's or the hook's source. twaiOcrV2's Planner made 159 shell
  calls and launched vLLM while planning.

Found by the live panel (toy 843, sonnet + grok-4.7 + gemini-4-neon
on Cursor):

- A quote of the reviewed document "verified" every concern. The
  second goal review had nine blockers, each quoting Goal.md. A quote
  of the text under review no longer counts
  (`PANEL_REVIEWED`).
- Grep with a glob and no path was denied as a whole-tree read; a glob
  that matches no forbidden file is now allowed (`glob_reaches()`).
- A `forbid_read` DIRECTORY did not cover the files under it (from
  preview.2); fixed in `forbidden_path()`.
- `journal/traces/` held the forbidden source an earlier session had
  read. It is forbidden whenever `forbid_read` is set.
- Each member reported every member's hook denials; the panel now
  reports them once.
- agy's model IDs carry their effort (`gemini-4-hydrogen-high`), and
  agy refuses an `--effort` that disagrees. The panel's agy member died
  twice on `--effort medium` and the panel degraded to two members, as
  designed. The ID now wins (`other_cli()`).
- A panel interrupted mid-review left three registered worktrees in
  /tmp. Snapshot directories now carry the driver's PID, and
  `drop_stale_snapshots()` removes those of a dead driver before each
  panel.
- agy's `grep_search` names the project root as its `SearchPath`, which
  the hook did not read as the whole tree. Cursor's Grep names its path
  under a key the hook did not know, and a search of one file was
  denied as a whole-tree search (`search_paths()`). Brace globs
  (`**/{Goal.md,Concept.md}`) are now expanded. A forbid denial now logs
  the raw arguments.
- Goal.md's `budgets.max_iterations`, which `check` asks for when a role
  is unmetered, was read nowhere; it now caps every experiment.
- What the evidence rule did on the toy: after the change, 3 of
  sonnet's 4 blockers in round 4 were quotes of Goal.md and became
  advice. Every member's verified blockers cited Findings.md,
  Architecture.md, baseline.json or a command. The three models,
  reviewing blind, converged on the same four defects (grid endpoints,
  `name`/`note` against "lr only", U1 unbounded, the source in git
  history).

The goal run (toy 843, sonnet-5.5 + grok-4.7 on Cursor + gemini-4-
hydrogen on agy; reached, USD 4.78 metered, 1.2 h): the panel decided at
every point -- contract twice, first green, the declaration (3/3
CONFIRM), the conclusion. Wall time per panel was the slowest member's
(grok, 4-16 min; agy 1-5; sonnet under 2).

- The first contract review's only blocker came from agy alone, with a
  command the driver re-ran: the Planner's one-line Monitor Profile --
  the form task-ticket-format.md shows -- parsed as kill string
  ``SWEEP-FATAL`; `stall_min: 5`;``, which never matches. One member's
  reproduced evidence blocked, as designed; the parser now ends a field
  at `;` (`kill_signatures()`, `stall_profile()`).
- Every conclusion was logged "split": three blind answers never match
  word for word. Split now means the verdict words differ; each answer
  is listed in the panel section.
- A Grep of `.claude` filtered to `*.md`/`*.py` was denied because a
  forbidden `.sh` sat under `.claude`, and one of `.claude/hooks` for
  `*.py` because the glob string was read as a path. A search now reads
  a forbidden file only when the file is under its path (none: the
  whole tree) AND its glob matches it; a forbidden directory is matched
  through the files in it.
- Milestone deferral stayed unexercised live: the plan had two tickets,
  the first preceding the Trial, so both were audited. The offline
  tests carry it.
- agy's member quoted `d714b93` (a `forbid_text` string) in its own
  Evaluation.md and was denied the write; it rewrote it and confirmed.
  The rule is mechanical by design.

### 8.4.0-preview.4 — a goal review that converges; no tmux

Mark (2026-12-04): the evidence rule as it stands ("A"); then G1-G5
for a goal review that never ran out of findings, and T1, "拿掉tmux".

Why it did not converge (the preview.3 toy, 14 -> 7 -> 7 verified
blockers over four rounds, then `--accept`): every round was a fresh
reviewer of the whole Goal.md, told "nothing will review it again" and
asked an open question. The same issue came back four times (U1's range),
the known hook limits every round, and each fix's new wording grew new
edge cases.

- G2 / G3: a blocker fails one of six fixed checks (`GOAL_CHECKS`,
  C1-C6) and names its consequence -- a wrong reached / impossible /
  unreached, or spend that cannot answer (`goal_blocker_problem()`). The
  rest is advice. The evidence rule applies with or without a panel; a
  single reviewer's commands run in a snapshot, never in the user's
  tree (`check_goal_blockers()`).
- G1: each blocker becomes an item `G<n>` in goal-review.json; the user
  accepts one in their words (`review-goal --accept G<n> "<why>"`); the
  known hook limits are accepted up front; the final evaluation lists
  what was accepted. (The preview.2 report said it already did; it did
  not.)
- G4: round 2 on reviews only the diff of Goal.md and Findings.md and the
  open items. An open item not re-filed counts as fixed; an unchanged
  text is not reviewed again ($0).
- G5: at most five questions, for what only the user's intent settles.
- The Mode 0 text no longer claims nothing reviews the goal again.
- T1: `start` launches the driver detached in its own session, output
  appended to logs/driver.log; the driver lock (8.3.3) answers "is it
  running" for `start` and `status`; `loop.py stop` replaces killing
  the tmux session.

Found live and fixed:
- `stop` orphaned a running trial: the driver had no SIGTERM handler, so
  no cleanup ran, and a trial runs in its own session. SIGTERM now
  unwinds like Ctrl-C (`_terminated()`); the trial is killed with its
  group and `stop` waits past the kill grace. A stop ends in one line,
  not a traceback.
- An item could not be accepted once Goal.md was edited for the others;
  accepting an item is now independent of the text (accepting the whole
  review still is not).
- `status` said nothing about the driver between experiments.
- A panel's items are printed grouped by check: members raise the same
  issue in their own words.

Live (2026-12-04):
- Project toy (one reviewer, a four-part CLI goal): REVISE 4 -> REVISE
  2 open + 1 new hole the edit made -> OK in round 3, $1.19; two items
  accepted (maintainer test). The goal reached in one experiment
  ($3.27): three tickets, the first two deferred under the milestone
  cadence, the first-green audit told to cover them and running
  `git diff <base>` over all three -- milestone deferral's first live
  run.
- Experiment toy (panel of three, the shipped vague goal): 14 -> 2 ->
  OK in three rounds, nothing accepted; 13 items marked fixed in round
  2. The same goal text drew 7 verified blockers in preview.3's last
  round. The goal then reached in one experiment ($4.55): contract OK
  in its first review (preview.3 needed a REVISE), the panel unanimous
  at every point, the answer worded as the goal asked ("not reached at
  the eight sampled learning rates"). `stop` was tried twice: during a
  planner session (resumed into the plan) and during the sweep (the
  trial killed in under a second, nothing orphaned; the resume re-ran
  the Trial ticket and the sweep skipped its finished points).
- A forbid denial cut the call at 600 characters, in its full record
  too, and hid which part of a long audit command was denied; the full
  record now keeps the whole call.

### 8.4.0-preview.5 — the driver's suite, slimmed

Mark (2026-12-04): "接下來討論把tests瘦身"; the proposal (D1-D9)
accepted with D3 as several files and a preview of its own.

The suite was one 9,182-line `test_loop.py` ordered by release and
incident: one component's tests sat in up to fourteen classes, a
passing run printed ~158,000 lines of driver log, and it took 41 s.

- Split by component into `.claude/driver/tests/` (harness, hook,
  contracts, plan, trial, iterate, dispatch, goal, cli, docs);
  `test_loop.py` is a runner, so the README command is unchanged.
- 79 hook tests that asserted only verdicts are 262 lines of
  `hook_corpus.json`; `expect` gains `logged`. The hook is decided
  in-process (`hook_verdict()`), checked first against the subprocess
  on all 450 calls the suite made (0 disagreements); a few cases still
  run the executable.
- Fixed waits shortened or replaced by polls; one stub
  (`DriverCase.script()`) for the scripted sessions; tests that checked
  one function case by case are tables.
- Measured before and after with coverage.py, hook subprocesses
  included: `loop.py` 92 %, the hook 96 %, no line lost (two lines of
  `group_alive()`'s /proc race are hit or missed run to run).
- Found on the way: a runtime-clock test called `wait_approval()`,
  removed in preview.1, and passed on a stub four other tests leaked;
  `TestValidateGoal.assertDies` never checked its message, so six
  refusals passed on any exit; an empty test class. All fixed or
  deleted.

597 tests, 9,182 lines, 41 s -> 311 tests, 5,755 lines (+ 455 lines of
corpus data), 11.5 s; a passing run prints 5 lines.

### 8.4.0-preview.6 — the audit record, git exclusions, the toy scripts

From the preview.5 live runs; Mark (2026-12-05) chose 1A, 2A, 3A+3B
and no change for 4 (the toy's own records commit an absolute path).

- **An audit record may quote a forbidden text.** The project toy
  forbade `git clone`; its goal-audit Evaluator was denied the clone,
  quoted it in Evaluation.md, and that Write was denied too: the full
  record was lost. A Write / Edit of `Evaluation.md` or `verdict.json`
  now skips `forbid_text` (they are never run); `forbid_write`, the
  matrix and every other file stay checked, so a /tmp script holding
  the string is still denied. (preview.3 saw the same and kept it
  mechanical; this reverses that.)
- **A git reader reads what it does not exclude.** `git diff A..B -- .
  ':!bench/train.py'` was denied: the `.` reached the file the
  exclusion left out. `:!x`, `:^x`, `:(exclude)x` are now read; the
  gitignored `journal/traces` is not a git reach. A git denial says
  `--stat` / `--name-only` / `--quiet` are not reads. `git diff A..B`
  with no path stays allowed (milestone audits use it), a known limit
  like `git show <commit>`.
- **The toy scripts leave the toy.** `toy_experiment.sh` carries the
  harness source and was copied in with `.claude/`, so `forbid_read` on
  `bench/train.py` left a readable copy. Both scripts delete
  themselves from the toy, and are not template files (a toy without
  them reports no drift).

Live (2026-12-05), project toy only: goal review 2 rounds (USD 0.71;
G2 the line format fixed, G1/G3 accepted as a maintainer test), reached
in one experiment in 6 min, USD 2.90; 18 tests, 0 failed, cli_ok 1.
The toy had no `toy_*.sh` and reported `8.4.0-preview.6` clean; the
goal audit's record was kept (`journal/raw/goal-*/goal-evaluation.md`;
lost in preview.5). The exemption itself was not exercised: no record
quoted a forbidden string. One denial: the contract review checked the
plan for forbidden strings with `grep -nE "...|curl |..."` and was
denied — `forbid_text` is literal, a pattern included.

### 8.4.0-preview.7 — from the twaiOcrV2 retro: the human where only they can judge

The first real goal on 8.4 (twaiOcrV2, preview.2; reached at $290,
signed off with caveats) and its retro's ten problems. Mark
(2026-12-07): the Ask must ask far more about the human's evaluation
— what display, how to minimise effort, and if the loop cannot judge,
spend the user's time there; the human only at the Ask, at the final
evaluation, and when the direction turns out wrong; technical debt
does not belong in Findings. Two commits:

- 82337af, mechanical:
  - restore_tree() put back the driver's own files: before `start`
    writes .gitignore, a review-goal round's events were deleted (the
    preview.6 toy kept 5 events of two rounds; twaiOcrV2's $10.03 of
    goal review never reached events.jsonl).
  - A Planner ran the suite with GIT_DIR exported at the worktree; the
    suite's own git commands wrote 27 commits and core.worktree into
    the real repository. The hook denies a git location variable
    outside /tmp; the driver puts back HEAD, the branch and git config
    after every session (`git_restored`).
  - Role tables from the sessions that ran (models per role; the goal
    record's table includes the Strategist).
  - Two Planner Self-Check lines (a one-item run before a long Trial; a
    new file's directory-listing tests in its Boundary).
  - `start` refuses while a signed-off goal is unmerged or Goal.md is
    one already signed off.
- 3595f78, the human:
  - The Ask asks the human evaluation first and most: what, the rule
    with worked examples the user judges, the screen (`human_display`),
    the least effort, what the judgements decide; review check C7.
  - Mode 7: before "reached", an Evaluator does the user's step on
    public data by that rule; FAIL sends the chain on.
  - `redirect`: the Strategist's third declaration, confirmed like the
    others, stops the goal until the user changes Goal.md, reviews it
    and starts again. `start` needs notify.sh or `--no-push`.
  - Backlog by kind: defect carried, fact Known, question Open, debt
    stays in the record. A plant the suite misses is RETRY or a defect.
  - The conclusion lists decisions only the user can make, numbered;
    `signoff` names the ones the words leave out.

- 0793577, A1 (found by the preview.7 toy's goal review): a copy or
  archive of a directory holding a forbid_read file reads it (`tar`,
  `zip`, `rsync`, `cp -r`, `git archive`, `find -exec`), unless it
  leaves the file out or copies the whole project into /tmp, where the
  copy stays guarded by its path; what is left is a known hook limit.
  The later-round goal review prompt named only C1-C6; it reads the
  range from GOAL_CHECKS.

311 → 326 tests.

### 8.4.0-preview.8 — from the preview.7 toys

The two preview.7 toys both reached (project: 2 experiments, $6.82;
experiment: REFUTED in 2 experiments, $12.28 of $12). Six findings;
Mark (2026-12-07): "1–6 照你的提案做". One commit, 86a1097:

1. The contract review's pre-gate share counts the plan phase's own
   spend. A replan was measured on the whole experiment's: at $5.93 of
   $8 one free deterministic rejection ended the experiment unchecked.
2. The final evaluation (Mode 6, Mode 7) may pass `max_usd` by 10%:
   the declaration left $0.02 and a conclusion member died on the cap.
3. A conclusion one member audited says so in the goal record.
4. The audits' backlog and carry lines are filed into Findings before
   the close-out drafts, and the close-out is told their ids: drafted
   after, Findings held three pairs of duplicates. A carried line
   loses its kind label.
5. The role table has a row for the panel.
6. Recorders alone (`>= 0`) are refused: an empty run read green. The
   probe rule had been sending every bar without a probe to `>= 0`;
   one criterion now reads red when nothing ran, and a build gates on
   the bars that define done.

326 → 329 tests.

### 8.4.0-preview.9 — the owner's design, example and pages

From twaiOcrV2's second goal (2026-12-05 to 12-08; retros of 12-07 and
12-08, and the owner's own account on 12-08). Fifteen experiments and
$615 in, no converted legal page had reached the owner. Their words:
the first goal, an exploration, went well; when they needed to
converge "整個專案就很難控制" — they wanted to walk the pipeline once,
set the judges and recognisers, convert, and label. What the records
show:

- **The owner's decisions about HOW had no home.** They went into the
  frozen `Goal.md` as criteria (72 `reached` lines, 37 KB) and into
  `Findings.md` as dated entries (G2-D1 to D33 in three days), among
  191 facts a Strategist weighs.
- **Nothing showed the system as it stood.** The current design was
  spread over Concept, Goal, Findings and a 20,000-word Architecture.
  A page made by hand from the records on 12-08, and one design page
  traced through every layer, were "是我要的"; three things read off
  them in a minute had been buried (the overlay check as the largest
  source of items sent to the person, 94 of 218; adjudicators mostly
  wrong against the owner's answers when they picked; the anchor
  recogniser the worst of three on text).
- **The product reached the person last.** Goal 1's review page was
  first used as the owner would use it at sign-off.

Mark's decisions (2026-12-08, "1,2,3,4,5 同意"): an example every
project keeps runnable is the backbone; a design file apart from
Concept; three kinds of unit on one engine instead of phase modes; an
interactive session as a new command; delivery in that order. This
release is the first two.

1. **`Design.md`**, the owner's: one page, a row per component with
   `open` / `decided` / `deferred`. Read-only to every session of a
   loop (hook), written with the user in `[init]` and `[discuss]`.
   `design_problems()` refuses a malformed or oversized one at `start`
   (1,200 words, a CJK character counting one — whitespace counting
   reads a page of Chinese as a dozen words). A `decided` row binds the
   Strategist, the Planner and the contract review.
2. **"Built" is the driver's mark, not the owner's.** The close-out is
   given the decided rows not yet built and names those the tree now
   does, with evidence; the driver stores the row's text hash in
   `journal/design.json`. An edited row is "not built yet" again
   without anyone clearing anything — the row "Muse is no longer a
   judge" would have shown as decided-not-built from 12:05 on 12-08.
3. **`scripts/example.sh`**: one input end to end on data every role
   may read, writing `views/example.html`. The driver runs it at every
   close-out, after the `exp(loop):` commit, inside
   `example_timeout_s` (600 s); a missing or failing one is told to the
   next Strategist and shown in the digest. How to build it, and that
   costly stages are replayed from stored output, is
   `skills/example-view/SKILL.md`.
4. **`views/status.html`**, the driver's (`views.py`, data in, HTML
   out): where the goal stands, the design and what of it is built,
   the example, the experiments, Findings. Rewritten at each close-out
   and at the goal's end; `loop.py view` does both any time (the
   example is not re-run while a driver holds the tree).
5. The Ask is told that HOW is not a goal, and to offer rigor the user
   did not ask for as a choice with its cost (the held-out freeze of
   goal 2 was not the owner's wish).

Not in this release, agreed and next: the interactive session; units
of three kinds with ceremony by stakes and the owner's queue; the
contract review that converges (retro 12-08 recs 1 and 2); size caps
on contracts. Word caps held by cutting, not raising: every line added
to a capped file removed one.

329 → 345 tests.

### 8.4.0-preview.10 — `[pair]`: the user and one session, together

The third of Mark's decisions of 2026-12-08 ("互動 Session 好像比較符合
需求"; the name `[pair]` proposed the same day). In twaiOcrV2's second
goal every decision of the owner cost one experiment ($20–64, 1.5–12 h),
so they copied the review page out of the tree
(`data/work/owner-trial-g2e11/`), changed it by hand, forbade the loop
the directory, and asked for it back in G2-D33. The framework forbade
the session they needed: a Planner may not touch code, a Generator may
only execute a ticket. The precedent is this repo's own Maintainer
authority (`MAINTENANCE.md`): propose, the user agrees, change, test.

1. **`loop.py pair start` / `pair end "<what was decided>"`.** `start`
   refuses beside a running driver, an experiment in flight, a goal in
   another worktree or one awaiting sign-off; it writes
   `pair-state.json`, runs the example and rewrites the status page.
   `start` of the DRIVER refuses while the marker is there
   (`pair_held()`): the two never hold one tree.
2. **The hook holds the session.** An interactive session has no
   `CDD_ROLE`; with the marker in the project root it is role `pair`:
   it may write code, tests, core files and `Design.md` and may commit,
   never push; `Goal.md`, `Findings.md`, `journal/`, `.claude/**`, the
   marker and Goal.md's `forbid_read` / `forbid_write` / `forbid_text`
   stay closed. Before this a `[discuss]` or manual session was held to
   nothing, the forbid lists included.
3. **One audit at the end, of everything.** `pair end` refuses
   uncommitted work, then has ONE Evaluator ("Mode 8", stated whole in
   the prompt; capped at `PAIR_AUDIT_USD`) audit `base..HEAD` by
   executing: tests, the example, the decided rows against the tree, a
   change nothing accounts for. It blocks nothing; `fact:` /
   `question:` / `defect:` lines are filed in Findings, decided rows it
   showed are marked built, the driver writes `journal/*-pair.md` and
   commits `pair(loop):`. `--no-audit` is the user's, and the record
   says so.
4. **`skills/mode-pair/SKILL.md`**: start from the pages; one decision
   at a time, said back with its cost before anything changes;
   `Design.md` before code; show the example after; stop when the user
   stops. A question that needs a long run becomes an Open entry for
   the loop, not a job in the session.

What it gives up, on purpose: the session marks its own work until the
closing audit, and nothing but the hook and the tests stands between
the user's word and the tree.

345 → 356 tests.

### 8.4.0-preview.11 — a contract review that converges

From the twaiOcrV2 retro of 2026-12-08 (problems 1, 2, 4; its
recommendations 1 and 2), agreed with Mark the same day as "審查瘦身",
and reproduced by the preview.9 experiment toy, whose first experiment
ended with no ticket run after two plan-gate refusals had used both
revisions. In goal 2, 18 of 35 contract rounds were REVISE and each
round's blockers were new; four experiments ended at review ($134,
6 h), one on a blocker its own round-2 fix had caused; "verified"
meant the evidence reproduced, not that the defect mattered; and five
plans the review passed still failed in execution, while a 30-minute
dry run found three defects.

1. **A blocker names a check and its consequence.** `CONTRACT_CHECKS`
   K1–K5: a criterion that can read green without the work; a plan
   that cannot run as written; irreversible or forbidden spend;
   something settled contradicted (a decided Design row, a Goal
   constraint, a Ruled out entry); an experiment that cannot answer
   what it names. Everything else a review says is advice and goes to
   `carry`. A REVISE that names no such blocker sends nothing back.
   Mode 0 converged the same way (C1–C7, preview.4).
2. **Two rounds, the second of the change.** `MAX_REVISIONS` 2 → 1.
   Round 1's blockers get ids; the text it read is kept in
   `logs/contract-review/`; round 2 says which ids are still `open`
   and may raise a new blocker only where the text changed.
3. **An experiment is no longer ended by a review**, except on what a
   replan cannot put back (`CONTRACT_ENDING`, K3) or a review that
   wrote no readable verdict. Any other open blocker rides to the
   Generator and the audits as carry (`contract_open`), where
   execution settles it.
4. **A deterministic refusal costs no round**: `plan_problems()` is
   fixed in its own loop, up to `MAX_GATE_FIXES` (3).
5. **The panel reviews what counts.** `is_counted()`: the contract
   says `"counted": true`, or a criterion writes a file the goal's
   `reached` reads. Only then do the contract and the first green go
   to the panel; the goal review, a declaration and the conclusion
   always do. In goal 2 the panel's Opus member alone was 22 % of the
   spend and its slowest member 17 % of the runtime, and a first-green
   panel changed one outcome in twelve.

Kept, though now redundant in part: `PREGATE_SHARE` and
`max_review_rounds` (with one re-review per plan phase the second can
only bind across replans), and the `CRITERIA CONCERN` / `OPEN
ASSUMPTION` gate lines, which fired in neither twaiOcrV2 goal. They
are on the deletion list for Mark, not removed here.

356 → 365 tests.

### 8.4.0-preview.12 — the owner's queue, a clean end, and sizes

Six defaults put to Mark on 2026-12-08 after the preview.11 toys
("同意"), all from twaiOcrV2's second goal.

1. **One criterion for what is only reported.** `{"reports": ["a",
   "b"], "source": "<file>"}` is green when the file holds each value
   as a number; `read_contract()` reads it as `values_not_reported ==
   0`, so every function that takes a criterion takes it. g2-e14's
   contract had 112 criteria, 106 of them `>= 0`: a line each for every
   reviewer, for `status`, and an event per check (8,534 `criterion`
   events in the goal). The probe rule's refusal now says "report it",
   not "write `>= 0`"; reported values alone are still refused.
2. **Sizes, refused by code.** An experiment holds 12 bars
   (`experiment_problems()`), a plan 8 tickets still to run
   (`plan_problems()`; a replan's fix tickets do not count the done
   ones), a goal's `reached` 15 bars (`goal_size_problems()`, at
   `review-goal` and at the first `start` only, so a goal already
   running is never refused). `budgets.max_criteria` / `max_tickets` /
   `max_reached` in Goal.md or cdd.json change them. Mark's own G2-D32:
   "每個實驗要小（g2-e14 六張票 112 個條件在合約審查三輪未過）".
3. **`loop.py next "<what>"`.** The owner's queue (`next.jsonl`, theirs
   alone: the hook denies every role). While it holds a step the
   Strategist is told to write THAT experiment and choose nothing; a
   declaration it writes instead goes back. The step leaves the queue
   when its contract is accepted, and the experiment is marked the
   owner's. In goal 2 the same wish travelled as a Findings entry among
   191 (G2-D29, D31, D32). The Strategist's session is still paid:
   skipping it means the Planner writes the contract, which is later.
4. **`loop.py end-experiment "<why>"`.** A flag `end_check()` honours
   between sessions, between tickets and at each trial poll (the
   trial's guard stops it, with its grace); the experiment ends
   `ended by the owner` and is closed out. Goal 2's owner had to cut
   `max_wall_hours` 14 → 1, which killed a healthy trial at 3 h 40.
5. **Goal review: two rounds, then the user's call.**
   `GOAL_REVIEW_ROUNDS`. A third `review-goal` buys nothing: the edit
   is recorded (`unreviewed_edits`), and each open item is closed by
   the user with `--accept` and a reason. A new goal title, a redirect
   or `--new` starts a new review. The preview.9 project toy took
   three rounds with one reviewer, a new blocker each; goal 1 took
   seven and goal 2 five, every blocker closed by adding a clause.
6. The status page and `status` show the queue.

Not done, agreed for later: the `change` and `run` kinds of unit (an
owner's step that skips the Strategist and the contract), and the
deletion list.

365 → 382 tests.

### 8.4.0-preview.13 — units of three kinds, and the deletion list

Mark's five decisions of 2026-12-08 ("都照你建議"): a change and a run
live inside a goal (budgets and forbid lists are there); only the
owner starts one; a change has no contract review; a run's Trial
ticket is still the Planner's; the labelling screen is the project's
own component, not the framework's.

1. **`loop.py next --change | --run [--usd=N] "<what>"`.** A queue row
   carries its kind. For one, `phase_strategize()` buys no Strategist:
   `write_owner_unit()` writes `Experiment.md` from the owner's words
   (`"kind"`, type `modify` / `experiment`, no criteria, a budget of
   `--usd` or what the goal has left, one replan).
2. **The contract is in `Plan.md`.** The plan opens with a `## Contract`
   json block (`PLAN_KEYS`: criteria, preflight, evaluation_cadence,
   monitor, design); `budgets`, `models` and the owner's words are not
   the plan's to set. `phase_owner_gate()` reads it, holds the plan to
   its kind, and `compile_unit()` writes it into `Experiment.md`, which
   the rest of the engine reads unchanged. No review is bought; a
   refusal goes back to the Planner as any deterministic refusal does
   (`gate_fixes()`, shared with the contract review).
3. **What the gate holds a change to**: `design` names rows of
   `Design.md` that exist and are not `deferred`; criteria are optional
   (a change with none is done on its tickets and its closing audit),
   and when present cannot all be recorders. Whether the diff
   CONTRADICTS a decided row is not rule-bound: the closing audit
   reads for it.
4. **What the gate holds a run to**: a bar that reads red when nothing
   ran; a ticket with a `Trial:`; no Boundary entry that reaches a
   git-tracked file (the message says `next --change`); each source a
   new path. Its tickets are not audited one by one — first green
   included — because nothing is built on them.
5. **The closing audit** (`final_prompt()`): a change's whole diff since
   the unit began (`st["base"]`) against the owner's words, by
   executing; a run's provenance, never its quality.
6. **The close-out** asks an owner's unit for facts, not for an answer,
   and a run for up to five outputs to open first (`inspect`: the ones
   most likely wrong), kept when they are on disk and shown in
   `status`, on the status page and in the digest.
7. `status`, the page and the final evaluation's chain say whose a
   unit was (`unit_label()`), which also closes the preview.12 gap: an
   owner-set question was marked only in its "why".

**The deletion list**, and a defect it uncovered:

- `auto_gate()` ended an experiment on any review that had not said
  OK. preview.11's "an open blocker rides as carry and the experiment
  runs" therefore ended at the gate; its test stopped at
  `phase_contract_review()` and no toy reached round two. The gate now
  only records that it cleared.
- `CRITERIA CONCERN:` / `OPEN ASSUMPTION:` lines are gone: a second way
  to end an experiment outside K1–K5, which no round could clear. Such
  a defect is a blocker under its check, or carry.
- `PREGATE_SHARE` and `budgets.max_review_rounds` are gone: with two
  rounds per plan phase they could only decide which plan ran with one
  review instead of two.

383 → 391 tests (six removed with what they tested, fourteen added).

Found by the first live run (8413 experiment toy, 2026-12-08) and fixed
in the same release:

- **A run's replan was refused for naming its own outputs.** The gate
  asked `git ls-files`, and the first ticket's `feat(loop):` commit had
  made the run's own files tracked: three free fixes went on it, the
  last allowed. "Tracked" is now tracked at the commit the unit began
  at (`st["base"]`).
- **A Boundary entry is read literally.** `lr-{0.003,0.01,…}.log` was
  split on its commas into entries `0.01`, …, which the output gate
  looked for as files: a RETRY after a 26-minute trial, an adjudication
  and a replan. `plan_problems()` now refuses a glob or a brace
  expansion in a Boundary (the hook's `in_boundary()` never matched
  one). The audit filed this defect itself.
- The record's `## Request` is the owner's words whole (`"words"` in
  the driver-written contract), not the 90-character title.

391 → 393 tests.

### 8.4.0-preview.14 — from the first project opened on preview.13

Source: `journal/retro-20261210.md` — one day of a new project: `[init]`,
the Ask phase of a `[loop]` that was never started, and a `[pair]`
session of 4 h 16 min whose closing audit returned FINDINGS. No driver
experiment ran. The owner decided all eleven items (2026-12-10).

**What the day showed.** The owner knew what to measure and came back
every 20–50 minutes. `[loop]` was not chosen because the Goal Setter
put its overhead at "60–90 minutes per experiment" — a figure nothing
had measured — and `[pair]` forbade long work, so 172 of the pair
session's 256 minutes went on five sweeps the rule said not to run,
launched from the session's own shell with none of a trial's checks.

1. **`loop.py pair run [--stall-min=N] -- <command>`, `pair wait`,
   `pair kill`.** The driver owns a pair session's long run as it owns
   a trial: a detached supervisor (`pair_supervise()`) launches the
   command in its own process group at a CLEAN commit, one at a time,
   output in `logs/pair-run-<n>.log`; kills the group on the stall
   clock or on `pair kill`; and records command, commit, minutes and
   exit code in `pair-state.json`, which the record (`## Runs`) and the
   closing audit are given. `pair wait` blocks at most nine minutes
   and exits 1 on a run that ended badly. Incidents: a foreground wait
   hit the 600 s Bash cap and left an engine holding 60 GB of GPU
   memory (12 min); `until ! pgrep -f setup_install.sh` matched its own
   command line (24 min); at least eight comparisons were one-off
   inline scripts, so the audit's debt was "nothing committed
   reproduces the report". This revises the preview.13 decision that a
   run lives only inside a goal: `next --run` is still the goal's, with
   a Planner and a provenance audit; `pair run` is the session's, with
   the owner there. A measurement is no longer a `Design.md` row (the
   page was at 1,141 of 1,200 words after eleven rows of sweep
   parameters).
2. **The forbid lists bind the user's own sessions, and live with the
   project.** The hook left before reading them whenever `CDD_ROLE` was
   unset, while three documents said "every session": `data/` and
   `private/` were open to `[init]`, the Ask phase, the session after
   `pair end` and `[retro]`, and the Goal Setter had told the owner the
   hook held them (it had tested as a loop role). `hold_interactive()`
   now applies `forbid_read` / `forbid_write` / `forbid_text` there —
   never the matrix, never fail-closed on a call it cannot parse, and
   not `forbid_text` on the calls that write the lists themselves. The
   lists may also be set for the project in `.claude/cdd.json`
   (`loop.py init --forbid-read a,b …`): Goal.md's are added to them.
   A list that lived only in Goal.md held nothing before the first
   goal, between goals, or after a sign-off archived the file.
   `journal/traces/` stays forbidden to loop roles only: `[retro]`
   reads it.
3. **`[init]` asks before it opens the user's data.** It had rendered
   five pages of a PDF and read three, eleven minutes before anyone
   asked whether an agent may; two non-sample previews were left in a
   cache no list covered. The answer goes through item 2.
4. **`decided` means the user said yes.** Three `Design.md` rows were
   written `decided` with content the session chose ("tell me if this
   is wrong"), and 132 minutes of sweeps started on silence. A row the
   session proposed stays `open` until answered; a user who is leaving
   says what may go ahead.
5. **The Goal Setter quotes a measured time or says it has none**, and
   proposes queueing known steps (`next --run`, `next --change`)
   before `start`.
6. **`"language"` in `.claude/cdd.json`** is appended to every role's
   prompt (`language_note()`): prose in the owner's language, parsed
   names untouched. One audit had put five English entries into a
   Findings.md of thirty-seven in Traditional Chinese.
7. **Five defects** (problem 9): `--stat=200` is a summary like
   `--stat` (the day's only denial); `design_prompt()` no longer cuts a
   row at 200 characters ("1／16／128" reached the audit as
   "1／16／1"); `pair end` leaves an untracked `Goal.md` out of its
   commit; `-h` / `--help` print the usage and an unknown option is
   refused (`loop.py init --help` had run init, and every `-` argument
   was dropped unread); `loop.py init` writes the driver's `.gitignore`
   lines, so a project's first `git add -A` no longer takes
   `events.jsonl` and `__pycache__`.
8. **Mode 8 has a specification**: `cdd-evaluator.md` names it and
   `skills/mode-pair/SKILL.md` lists what it checks, where the audited
   session reads it too. Added: the user's closing words against the
   diff, a `decided` row with no words of the user's, a number no
   committed script produces, forbidden data copied to where it is not
   forbidden, and EVERY Open entry (U8–U10 had been answered and stayed
   Open).
9. **`pair end`'s words are the user's or none**; what was asked and
   not done is said in them; the driver's last line asks the user for
   `## Feedback`.
10. `phase-authority.md` and `CLAUDE.md` now say what `mode-pair`
    said: a pair session writes Findings through `loop.py findings
    add`.
11. **Wait on a pid or a file, never `pgrep -f <name>`**
    (`generator-protocol.md`, `mode-pair`).

`loop.py init` is refused under a `CDD_ROLE`: with the lists now in a
file a driver command writes, a loop role could otherwise clear them.

Not taken: "one decision, one commit" was broken in five of ten commits
at no recorded cost; the example page's depth (one of five
measurements shown) was caught by the audit as it should be.

393 → 423 tests.

Found by the first live runs (2026-12-10, single sonnet Evaluator) and
fixed in the same release:

- **The audit cannot see a copy of what it may not read.** A hand-driven
  pair session was seeded with four defects. The Mode 8 audit ($0.36,
  one minute) filed three — the user's closing words asked for JSON
  output and the diff had none; a `decided` row whose Why was "proposed
  by the agent"; a Known entry no script produces — and five nobody had
  planted (the sweep's "200,000 words" were 255,877). The fourth, a
  test fixture that was one line of `private/notes.txt`, it reported as
  "no sign of copied private data": it had nothing to compare with.
  `forbidden_copies()` now does the comparing — the driver is not a
  session — over the lines the session added, whitespace removed (a
  CJK passage breaks its lines without a space), whole lines and
  quoted spans, 16 MB of forbidden text at most; the audit is given
  the file names and judges whether a match is data. On the rerun it
  filed the copy as a defect and said a new commit leaves it in
  history. Verbatim text only.
- `pair start` named "Goal.md's forbid lists"; it names both files.
- **An audit's planted copy was denied five times in one experiment.**
  The first loop on a project-level `forbid_read` (one owner's change,
  written in Chinese, `language` set: reached in 9 minutes, $3.59, plan
  and tickets parsed, Findings and the final evaluation in Traditional
  Chinese). The Evaluator copies the tree to plant a failure:
  `d=$(mktemp -d /tmp/plant.XXXXXX); cp -r . $d/t 2>/dev/null`. The
  hook allows the whole project into /tmp, but could not see that `$d`
  was /tmp, read `2>/dev/null` as the destination, did not take
  `<root>/.` for the project, and its message named one entry to
  exclude when the transcripts were a second. `scratch_vars()` puts a
  variable assigned once to a /tmp literal or a plain `mktemp` in
  place (the copy stays guarded through it); redirects are dropped
  before the destination is read; the message lists every entry. The
  five denied commands, replayed, pass.

423 → 426 tests.

### 8.4.0-preview.15 — the ruler first; exploring without a goal; five defects

Source: the [retro] of twaiOcrV2's first seven goals
(`journal/retro-20261217-twaiocrv2.md`), proposals 1 and 3 and its five
defects; agreed with the user 2026-12-17 ("都照你建議，執行並完整測試"). Six goals
signed off, $1,751, 183 driver-hours, 48 experiments — and the pipeline
the first five built ($1,619) lost by 2.5 times on label values (0.240
against 0.652) to sending the whole page to one untuned model, first
measured on day fourteen, in a two-hour trial outside the loop.

1. **The ruler** (`ruler.py`; `.claude/cdd.json` `"ruler"`; `loop.py
   ruler`, `ruler set`, `ruler score`). Of 155 bars in the six goals'
   contracts one was about output quality; the project had no ruler
   until day ten. One command scores one output directory; the driver
   runs it and books the row (`journal/scores.jsonl`), marked better,
   same or worse than the best past the noise. Rows compare only under
   the same key: the command, the deciding number, and the bytes of the
   files it is made of — a scorer edited to win starts a new, empty
   scoreboard. `simplest` and `ceiling` are the two rows every other is
   read beside. A loop role sets and scores nothing.
2. **A goal says what it `moves`** (`moves_problems()`, at `review-goal`
   and a goal's first `start`; never of one already running). Four
   answers, each checked against something written down: a `reached`
   number the ruler prints, from a value the scoreboard holds, with the
   simplest way already scored; words quoted from `Concept.md`; the
   ruler itself (a project's first goal); or the user's own sentence.
   Blocking with a one-sentence way out was the user's choice between
   blocking and warning. The status page, `status` and the final
   evaluation open with the line.
3. **An exploration** (`pair start --explore "<question>" --hours=N`,
   `pair run --try "<what is different>"`). The loop's unit is right for
   an answer that must hold and wrong for "which way wins": goals 3–6
   spent 14 % of their $652 on first-pass building and a median of two
   hours before an experiment's first finished trial. The user refused a
   seven-day goal and explored outside: 53 hours, about $100, 29 trials,
   the GPU busy 70 % of the time, and the way that won — with no record
   (scripts in a gitignored directory, one edited while it ran, two
   rulers misread). Now the same work inside `[pair]`: the driver gives
   each trial a fresh `trials/<n>/`, launches it detached at a commit,
   scores it, books it, refuses a script git does not keep, refuses
   anything before the simplest way has a number and anything after the
   hours, and says when the tree changed under a running trial. The
   session goes on by itself inside the list the user agreed. One audit
   at the end scores the best and the simplest again and looks for a
   reference answer in what the winner reads; the driver files the best
   beside the simplest way and what did not win. What wins is a lead
   until a short goal confirms it on data no trial was scored on. The
   alternative — the driver running the trials unattended, a role
   choosing each — waits until sessions prove too short for it.
4. **The five defects** (the commit before this one carries the detail):
   a forbidden path holds however it is spelled and for whatever
   command, and a directory is read only where the entry is; nothing
   `findings add` cuts is lost; a heading the ticket grammar does not
   read is sent back; a stop is the report's own status line.

Hook changes are now replayed over a project's real commands before they
ship (MAINTENANCE.md): 18,148 of them here, which found four false
denials no test had imagined, two in the new code's first draft.

### 8.4.0-preview.16 — the driver keeps the books; a design that can be beaten

Source: the same retro (`journal/retro-20261217-twaiocrv2.md`),
proposals 2, 4 and 5, agreed with the user 2026-12-17.

1. **HOW leaves `Concept.md`** (`mode-init`, `mode-discuss`). From
   2026-12-05 the direction named a layered pipeline, three models a
   layer, an arbiter that only picks. Forty-four experiment contracts
   never put one model reading the whole page beside it; an audit cited
   the layer count as the spec. The direction holds what is wanted and
   what must never happen; a method is a `Design.md` row.
2. **A `decided` row binds what is built, not what is measured**
   (`cdd-strategist`, `cdd-evaluator` Mode 1, K4). The Strategist was
   told "build it if it is not built, never contradict it", which left
   no way to spend one experiment on a rival. Now a simpler way may be
   measured at any time, and one that beats the design past the ruler's
   noise is a `redirect` with both rows: the design is the user's, so
   only they change it.
3. **A turn retires the old rows** (`mode-discuss`, `mode-loop` §2,
   `design_problems()`, the goal review's questions). Ten of 22 decided
   rows described a pipeline nobody ran any more, and six of 21 edits of
   the page only cut words to meet its cap. The Goal Setter lists what a
   goal departs from; the cap's message says delete before shorten.
4. **The goal reads the experiments' own files** (`goal_criteria()`). A
   `reached` source may be a pattern. The driver reads the newest
   experiment that finished (`done` or `answered`: its files were
   audited) whose own contract names a matching file that holds the
   metric; a file nobody answers for is never evidence. Six experiments
   of one project did nothing but write the one file `reached` named
   ($103, 7.5 h). Numbers that come from two experiments may describe
   two systems: the conclusion audit is asked.
5. **The driver scores an experiment** (`"score"`,
   `score_experiment()`, `book_score()`). 66 % of that project's source
   sat in packages named after experiments, half of it summaries and
   checks, and four of its last eight replans were defects there. The
   directory is scored after the ticket that changed it, so a red bar
   still reaches an Evaluator that can replan; the numbers file is
   written from the driver's own copy each time the criteria are read;
   the row is booked once, at close-out, and an experiment that ended on
   a defect leaves no number to compare with.
6. **The ruler stands still** (`plan_problems()`): a ticket whose
   Boundary reaches a file the ruler is made of is refused, unless the
   goal `moves` the ruler itself. An experiment that may edit the scorer
   measures itself.
7. **An audit can take a row off** (`void`). The closing audit of an
   exploration is the only one its numbers get; a `defect:` in Findings
   left the number standing as the best. The line is added, never
   removed, and every later verdict is read off the numbers again.
8. **A reported value need not be a number.** Two lists
   (`screen_models_used`, `scoreboard_methods`) read red for not being
   one. Nothing is compared with a reported value; `null`, an empty
   string and NaN still say there is none.
9. **Three questions at sign-off** (`DECISIONS_MAX`, `disclosed`). Five
   sign-offs asked 41, of which 27 were counting rules and disclosures,
   and were answered "as you suggest". A question is one whose answer
   changes what happens next; a fourth is listed, not asked.
10. **The driver counts refusals** (`refusals()`): two redirects and
    several replans were about how to count a refused call. The final
    evaluation lists them; they are never a bar.

Found by the live runs of 2026-12-17 and fixed in the same release:

- **A number that is already there** (`already_there()`). A toy put a way
  at 1.0 beside a decided pipeline at 0.15 and asked for 0.9 without
  saying which of the two it meant. Its goal review asked, and did not
  block; its Strategist, told that a rival past the noise is a
  `redirect`, weighed that in writing and planned the repair of the
  pipeline. What a model weighs, code can decide: a goal whose number the
  scoreboard already holds is refused until the user says in `moves.why`
  what it adds, and a Strategist who meets such a row mid-goal is told
  the choice is not its own.
- **The ruler by hand** (`ruler_by_hand()` in the hook). The first
  exploration whose answer did not come at once scored its drafts in
  /tmp and booked one try. While an exploration is open the session may
  not run the ruler; `pair wait` prints every number instead.
- **Three in a row is not the end.** A session given an hour stopped
  after six minutes and fifteen trials, 0.599 to 0.854, with neighbours
  untried; its audit said so. Three without a gain now ask for a
  different idea.
- **The audit that closes an experiment spends what the goal has left**
  (`closing_audit()`): one with its bar met died $0.15 into that audit
  on the $3 its Strategist had guessed, $4.7 of the goal unspent.
- **The loop's own papers may name a forbidden text** (`PAPERS`): seven
  of eight refusals in one goal were a contract, a plan, a declaration
  and four audits that said which path they had left alone. Only a plain
  `cat` heredoc or a
  Write is a paper; what another command reads, or the shell expands,
  still runs. Replayed over 18,186 real commands: ten freed, all of them
  papers, none newly refused.
- **Packing had a door of its own** (`copy_reach()`, `tar_packs()`).
  preview.15 said a forbidden path holds whatever command names it, and
  left `tar`, `cp -r`, `rsync`, `zip` and `7z` to the older rule, which
  knew `tar cf` and not `tar -cf`, and read `cp -r -f <dir>` and `rsync
  -x <dir>` as naming no source. Found by trying the 660 strings one goal
  had to list on the rule meant to replace them: 36 of 86 spellings went
  through. Now each tool has its own options, and `git add` names a path
  too. All 647 of those strings that hold a path are refused by that
  goal's `forbid_read` alone; the replay refused nothing new, so no
  recorded session had used one.
- **Sessions are told what is forbidden** (`forbid_note()`): in one goal
  the Strategist, the Planner, the Generator and an Evaluator each listed
  the held-out directory and were refused.

Not done: counting private paths, outside connections or left-over
containers for an experiment (a project's own rules decide what those
are); a score on held-out data booked beside the ruler's.
