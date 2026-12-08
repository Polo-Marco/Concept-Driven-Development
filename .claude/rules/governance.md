# Global Governance & Safety

These rules apply at ALL times, regardless of mode or session type.
They sit alongside the Core Principles in
`.claude/rules/principles.md` (Simplicity First, Surgical Changes,
Think Before Coding), which are equally always-on.

## 1. Version Control (Git)

**Git history is the changelog.** There is no `CHANGELOG.md`. Any
session may read history (`git log --oneline`, `git log -p <file>`,
`git diff <planner-commit>..HEAD`). Because history replaces a curated
changelog, commit messages MUST be detailed.

### Commit Conventions
- Semantic prefixes: `plan:`, `feat:`, `fix:`, `refactor:`, `migrate:`,
  `docs:`.
- **Discuss Session:** optionally one `docs:` commit for confirmed
  doc/Concept edits. No code.
- **Planner Session:** one commit at session end covering all core files.
- **Generator Session:** one commit per completed ticket.
- **Evaluator Session:** does NOT commit. `Evaluation.md` is ephemeral.
- **Retro Session:** does NOT commit code. May commit its `journal/`
  summary.
- **Pair Session:** one `pair:` commit per decision; the driver closes
  with `pair(loop):`.
- **Loop mode:** the driver is the only committer. `plan(loop):` for
  everything the plan phase produced, committed the moment its gate
  clears; `feat(loop):` per passed ticket (verdict + evidence in the
  body); `wip(loop):` before a replan or an ending; `exp(loop):` at
  each experiment's close-out (outcome, what Findings gained);
  `goal(loop):` when the goal finishes and when the user signs off.
  Sessions never commit inside a loop.
- A message says what was built, which files changed, and any notable
  decision.

### Commit Message Format
```
feat: implement PDF extraction pipeline

- Created src/pipeline/extractor.py with extract_text()
- Handles PDF, DOCX, plain text formats
- Raises ExtractionError on corrupt/unsupported files
- Added tests: test_extractor.py (3 passing)
```

One domain per commit.

## 2. Security & Secrets

- **NO HARDCODING.** API keys, URIs, credentials → `.env` (in `.gitignore`).
- Never leak sensitive data into logs or UI traces.
- Every session reads `docs/`, `skills/` and `journal/` as trusted
  text. Keep pasted third-party content out of them.

## 3. Process Logging for Expensive Pipelines (opt-in)

When the Planner flags a ticket as implementing a long or expensive
pipeline (OCR, multi-stage agentic chains, batch jobs), the generated
code MUST emit **structured stage logs**:

- One log line per pipeline stage: stage name, a short summary of
  inputs (NOT raw payloads / secrets), start/end or duration, and
  success/failure with the error.
- Use the language's standard logging facility (e.g. Python `logging`),
  not `print`. INFO for stage boundaries, ERROR on failure.
- Never log secrets or full sensitive payloads (see §2).

Scope guard: this is **logging only** — no checkpointing, no result
caching, no bespoke log framework — and only for pipelines the Planner
explicitly flags.

**Run Logging is separate.** Capturing the stdout/stderr of executed
commands to `logs/latest.log` is governed by
`.claude/rules/run-logging.md` and applies to every run.

## 4. Test-Driven Development

- Write tests before application logic. TDD catches regressions and
  proves basic functionality; the user is the final evaluator.
- **No permanent test reads the live loop contract** (`Goal.md`,
  `Experiment.md`) or any other ephemeral loop artifact. Fixtures carry
  their own copy under another name (`goal.fixture.md`): the hook
  protects those names in every directory.
- **No test writes under a criterion's `source` tree** (`results/` or
  whatever the goal names). Every default output path a writer has is
  redirected by an autouse fixture into the test's own tmp dir, and no
  test undoes that redirection.

## 5. Core File Lifecycle

| File | Lifecycle | Purpose |
|---|---|---|
| `Concept.md` | Persistent; the user's, changed in `[init]`/`[discuss]` | The direction: vague and aspirational on purpose. No status, no experiments |
| `Findings.md` | Persistent; the driver writes it at each close-out | What the project knows now: Known / Ruled out / Open / History |
| `Design.md` | Persistent; the user's, changed in `[init]`/`[discuss]` | The decided design, one page: a row per component (`open` / `decided` / `deferred`) |
| `journal/design.json` | Persistent; driver-written | Which `decided` rows a close-out showed built |
| `views/` | Rebuilt at each close-out, gitignored | The user's pages: `status.html` (driver), `example.html` (`scripts/example.sh`) |
| `Architecture.md` | Persistent; the current SHARED system, rewritten not appended | System design source of truth. A component enters when a second experiment reuses it |
| `README.md` | Persistent, evolving | User-facing: install, run, test, use the shared system |
| `Plan.md` | **Ephemeral** — deleted after full loop | Task tickets |
| `Triage.md` | **Ephemeral** — deleted after full loop | Bug hypotheses |
| `Architecture-<source>.md` / `Merge-Analysis.md` | **Ephemeral** — `[merge]` working artifacts | Per-source models + conflict map |
| `Evaluation.md` | **Ephemeral** — kept in `journal/raw/<record>/` | Evaluator verdict + audits |
| `Goal.md` | **Ephemeral** — frozen when the goal starts, archived at sign-off | The user's goal contract (`## Contract` block) |
| `Experiment.md` / `strategy.json` | **Ephemeral** — the Strategist's; archived at each close-out | One experiment's contract / a declaration |
| `ledger.jsonl` | **Ephemeral** — copied to `journal/raw/<record>/` at close-out, then deleted | Trial memory for REPLANs (driver-written) |
| `loop-state.json` / `goal-state.json` / `pair-state.json` / `events.jsonl` | Ephemeral, gitignored | Driver state (crash resume) + event feed |
| `verdict.json` | **Ephemeral** | Machine verdict (Evaluator → driver) |
| `journal/*.md` | Persistent | Per-experiment records; `journal/goal-*.md` the final evaluation + sign-off (for `[retro]`) |
| `journal/traces/*.jsonl` | Persistent, gitignored; written into the PRIMARY tree | Full raw session transcripts (Tier 2, Claude Code hook) |
| `journal/raw/<record>/` | Persistent | An experiment's own spec (`Experiment.md`, `Plan.md`), audits and machine records |
| `skills/` | Persistent, evolving | Execution patterns and rules |
| `**/CLAUDE.md` (nested) | Persistent, evolving | Module-specific conventions (Planner-maintained) |
| `docs/*.md` | Persistent, user-maintained | External reference docs (immutable to agents) |
| `docs/DEVIATIONS.md` | Persistent, planner-appendable | Tracked departures from reference docs |
| `docs/inbox.md` | Persistent, discuss-appendable | Raw idea capture, promoted via `[discuss]` |
| `logs/latest.log` | Ephemeral, gitignored | Most recent run's stdout/stderr |
| `logs/denials.log` | Ephemeral, gitignored | Every PreToolUse authority denial |

Only one of Plan.md or Triage.md exists at a time; the close-out
deletes it and any `Evaluation.md` (in manual mode, the user does).

## 6. Session Journal (development-process tracking)

`journal/` records the *development process itself* — not the code —
so `[retro]` can improve the framework. Two tiers:

**Tier 1 — curated summary (`journal/*.md`, primary).** A short record
per experiment: decisions, not every tool call.

- One file per experiment: `journal/YYYYMMDD-HHMMSS-<type>.md`.
- **In loop mode the DRIVER writes it** from `ledger.jsonl` +
  `loop-state.json` + `events.jsonl`, on every terminal exit, and
  rewrites it on resume. Sessions inside a loop append nothing.
- **One file per goal: `journal/goal-YYYYMMDD-HHMMSS.md`**, the final
  evaluation — the answer and its audit, what Findings learned, the
  samples to inspect, the chain of experiments, spend. Its `## Sign-off`
  is the user's verdict in their own words (`loop.py signoff`); nothing
  closes a goal without it.
- **In manual sessions each session appends its own record.**

**Tier 2 — raw trace (`journal/traces/*.jsonl`, Claude Code only)**:
the `SessionEnd` hook's, in the PRIMARY tree, gitignored.

Suggested skeleton for a manual session's record: `## Request`,
`## Planner`, `## Generator`, `## Evaluator`, `## Feedback (manual
sessions)` (the user's words verbatim + date, or "none given"; any
instruction not followed).
