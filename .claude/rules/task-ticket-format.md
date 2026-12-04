# Plan.md Task Ticket Format

Each execution step in Plan.md or Triage.md MUST follow this format.
The Generator executes these tickets mechanically. Goals of type
`experiment` use the experiment-ticket variant below. Rationale for
every rule here: `docs/loop-orchestration-design.md` §17 (framework
repo) and `git log -p` of this file.

## Template

```markdown
### Phase [N], Step [M]: [Descriptive Title]

**Input:** [Files/schemas the Generator reads from]
**Output:** [Exact files to create or modify]
**Spec:**
- [Concrete behavioral specification]
- [Function signatures with types]
- [Explicit error handling: what to catch, what to raise]
- [Edge cases to handle]

**Test Contract:**
- [test_name]: [input] → [expected output/behavior]
- [test_name]: [input] → [expected error type]
- [test_name]: [edge case] → [expected behavior]

**Manual Verification:**
- [What the user should inspect after tests pass]
- [Expected behavior from the user's perspective]
- [UX or integration checks that TDD cannot cover]

**Architecture:** [Sections of Architecture.md to read, comma-separated]
**Skills to Load:** @skills/[relevant-skill]/SKILL.md
**Reference Docs:** @docs/[file].md (Section: [Name])   ← optional
**Process Logging:** [Expensive | none]   ← optional, default none
**Audit:** [deferred | required]   ← optional; see below
**Depends On:** [Ticket IDs that must complete first, or "none"]
**Parallel Group:** [Label, e.g. A | omit for sequential]   ← optional
**Boundary:** [Exact directories/files the Generator may touch]
**Run Command:** [Exact command] 2>&1 | tee logs/latest.log
```

## Field Definitions

**Input:** What exists before execution. Source files, schema definitions.

**Output:** Exact files to create or modify. Be specific.

**Spec:** Behavioral requirements. Typed function signatures, explicit
error types, edge cases. No judgment calls for the Generator.

**Test Contract:** Named test cases. Minimum: 1 success + 1 validation
error + 1 edge case.

**Manual Verification:** What the user checks after the loop: UX,
visual and integration concerns TDD cannot catch.

**Architecture:** Which sections of `Architecture.md` the Generator
must load. The Overview is always loaded implicitly — list additional
sections (e.g. `API Surface, Data Models`). `Full` only if the ticket
genuinely needs the entire document.

**Skills to Load:** `@skills/` references for patterns and rules.

**Reference Docs:** Optional. Files in `docs/` that constrain the
implementation; the Generator then also reads `docs/DEVIATIONS.md`.

**Process Logging:** Optional. `Expensive` when the ticket implements a
slow/costly pipeline; the Generator then emits structured stage logs
per `governance.md` §3. Default `none`.

**Audit:** Optional. Under the default `milestone` cadence a ticket is
audited when it runs a trial, writes a criterion's `source`, precedes
a Trial ticket, or says `required`; any other waits for the next
audited ticket, which covers it. `deferred` skips the per-ticket audit
under any cadence; never on a ticket that introduces a mechanism. A
FIRST green and the final pass are always audited.

**Depends On:** Ticket IDs committed before this one starts; `none`
for the first. Everything depends, transitively, on the Environment
Setup ticket.

**Parallel Group:** Optional label, manual mode only (the loop driver runs
tickets in order). Tickets sharing it run concurrently
(`.claude/rules/parallel-execution.md`), valid only with
**pairwise-disjoint Boundaries** and **no intra-group dependency**. The
Environment Setup ticket is NEVER grouped; group only independent,
non-trivial tickets.

**Boundary:** Every file the Generator may touch; anything outside
stops the session. A nested `CLAUDE.md` inside it binds the ticket.

**Run Command:** Exact shell command piped through
`2>&1 | tee logs/latest.log` (`run-logging.md`). **Under ten minutes,
or it is a `Trial:`** — a Generator's Bash call is capped at 600 s;
anything slower is launched by the driver, or detached (`nohup … &`)
and polled. **Chain the regression sweep with `;`, not `&&`**, so a
failing writer does not short-circuit the sweep.

## Experiment Tickets

For `experiment` goals, tickets REPLACE the Test Contract with:

**Hypothesis:** [what this trial should demonstrate]
**Trial:** [exact launch command; the DRIVER launches it — output goes
to logs/trial-<n>.log]
**Metrics Contract:** [metric names + the exact file each is written
to, e.g. results/<loop>/gate1.json]
**Success Threshold:** [metric vs value; maps 1:1 to the Contract's criteria]
**Monitor Profile:** [`kill_on: <log text that means the run is dead>[, …]`;
`stall_min: N`; `writes: <path>[, …]`; the run's benign noise]
**Deadline:** [optional: `K × measured min/iteration × 1.5 = N min`]
**GPUs:** [N — GPU-hours are wall time × N; default 1; 0 for a CPU trial]
**Disk:** [bytes written per iteration/step, and what the trial deletes
as it goes]

All other fields are unchanged. Rules:

- **The driver kills on what it can read, no model watches.** `kill_on:`
  strings are exact log text of a dead run (`CUDA out of memory`,
  `Traceback`); never text a healthy run also prints — check the
  run's own noise.
- **`stall` is the driver's clock.** `stall_min` is sized from the run's
  longest legitimate silence (an eval pass, a checkpoint write), padded;
  `writes:` lists what the trial writes as it progresses. Without
  `stall_min` the driver never kills on stall.
- **`Deadline:` is optional, and arithmetic on a measured number when
  given.** The driver reads it to size the poll and to warn, never to
  kill; `## Trials` in the record gives the next one its measurement.
- **A shared-fate trial writes its infrastructure errors.** When the
  trial pulls from a registry, a hub, a mirror or a gateway, the Metrics
  Contract names `n_infra_error` and `infra_error_rate`, and the Goal
  gates on the rate. A resume never re-summarises a finished job whose
  trials carry infrastructure exceptions.
- **A Trial that must stop a server or leave a partial file handles
  SIGTERM**: the driver waits `monitor.kill_grace_s` (default 30 s)
  before SIGKILL.
- **`Disk:` is a contract.** K × the figure < `df` at launch, or the
  trial rotates; show the arithmetic.
- Detailed about OUTCOMES and interfaces, light on implementation
  path. A launched trial's config is immutable; a parameter change is a
  new trial via REPLAN.
- **One Trial per decision, not per arm.** Arms with a pre-registered
  early stop get their own tickets; arms that run regardless share one
  Trial ticket, so no audit idles the GPU between them.

## Planner Self-Check

Before ending the Planner session, verify for each ticket:

- Could the Generator execute without asking questions? Every
  signature typed, every error case explicit, Test Contract specific
  enough to write tests from, Manual Verification concrete?
- Does the Boundary list every file that will be touched — including,
  for every symbol the ticket retires, renames or changes, each file
  that imports or calls it (grep the consumers)?
- Does **Architecture:** list every section the ticket needs?
- Minimum change? **Process Logging** only for an expensive pipeline?
  Reference Docs listed, deviations logged?
- Is **Depends On** complete? Does a ticket that deletes or supersedes
  banked evidence depend on the ticket that PROVES the replacement?
- Can each Spec step be executed with only the inputs available at
  that point?
- Does some ticket's **Run Command** actually WRITE each Contract
  criterion's `source` file? Is each `source` writable by **at most
  one** ticket, whose Boundary names the FILE, not its directory
  (`plan_problems()` enforces this)? Zero owners is legal on an
  `experiment` goal, where the driver launches the trial.
- Is each `source` a path only THIS loop can write (`evidence_gate()`
  refuses a stable pointer or an unversioned file)?
- Does the Environment Setup ticket's Run Command EXERCISE a pinned
  harness's runtime path, not only install it?
- Any Run Command over ~5 minutes is a `Trial:` or launched detached.
- **Every number** a Test Contract, tolerance, routing rule or Spec
  premise depends on names its probe (`probe: <command> → <output>` in
  the Contract or `Findings.md`, or one you ran in minutes; a number
  that needs a model or a GPU is a Phase 1 probe ticket's output). A
  tolerance states its dtype and comes
  from a measured noise floor; a time bar for a path this loop has not
  run is `smoke × 1.5` at the run's actual concurrency; a buffer or
  tensor the Spec implies is sized (shape × dtype) against the device.
- **Every `*_ok` / `*_exact` / `*_match` flag or ratio names its
  denominator in the Spec and requires it ≥ 1.** A comparison over an
  empty set must read FAIL, never PASS; the Test Contract carries the
  empty-side case.
- Before the first GPU smoke of a new training path: is there a
  GPU-free config-probe ticket that trips every assertion the new argv
  can trip?
- If a replan's cause was an environment fact, does the fix ticket edit
  the environment script or the goal's preflight, not the Trial line?
- What does a stop after this ticket strand? Arm N's intermediates are
  deleted by the ticket that banks their LAST measurement; state the
  disk left behind on PASS and on a stop.
- For every **Parallel Group**: Boundaries pairwise disjoint, no
  intra-group dependency, Environment Setup kept out, grouping worth it?
- For experiment tickets: every Success Threshold maps to a Contract
  criterion; the Metrics Contract names the exact file; a `Deadline:`
  is K × MEASURED × 1.5; `GPUs:` matches the Trial's device count; the
  Profile carries `kill_on:`, `stall_min` and `writes:`; `Disk:`
  arithmetic fits `df` or the trial rotates.

Every gap becomes a potential Generator hallucination.

## `[Halt here]` Flags (manual mode only)

Placed by the user after reviewing Plan.md, never by the Planner. The
manual Generator (`start execution`) commits current work and stops at
a flagged ticket. **Loop mode ignores these flags**: the driver stops by
event (criteria gate, regression guard, budget caps, ESCALATE,
`pause-after`) and declares preconditions in the Contract's `preflight`.
