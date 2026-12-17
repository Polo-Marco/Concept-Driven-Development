# Concept-Driven Development (CDD) 8.4.0-preview.16

A session-based AI development pipeline that runs itself. You set a
**direction**, agree a **goal** toward it, and a deterministic driver
runs one experiment after another — fresh Strategist / Planner /
Generator / Evaluator sessions each — until the goal is reached or
shown impossible. Then it hands you one page to judge. Every line of
code traces back to a **Concept**; everything learned on the way is in
**Findings**. Git is the checkpoint system and the changelog.

> **Preview.** 8.4.0-preview.16 changes how a project is driven (a goal
> runs as a chain of experiments with no human gate between). It lives
> on the `cdd-8.4-preview` branch; deployments stay on 8.3.x until it
> is promoted.

**Works with Claude Code and Cursor**; `[loop]` runs on the Claude Code
CLI, and any role can run on Cursor's `agent` or Antigravity's `agy`
instead — an Evaluator from another vendor does not share the
Generator's blind spots.

## Why

AI coding agents forget their own decisions, invent architecture, grade
their own work, drift from external contracts, over-engineer, and hand
control back to you at every step. CDD answers this with a north star
the agents cannot move, structured files as external memory,
hook-enforced authority per session role, always-on engineering
principles, and a driver in place of your keyboard: success is read off
disk by code rather than judged by a model, and the goal is frozen so
no session can move its own goalposts.

## The Five Commands

| Command | Persona | Purpose |
|---|---|---|
| `[init]` | The Opener | Once per project: the direction (`Concept.md`), the setup, an empty `Findings.md` — or the migration of an existing project's core documents. |
| `[discuss]` | The Thinking Partner | Think. Change the direction with you; no code. |
| `[pair]` | The Pair | Change or measure it with you, now. You say what you want; one session records the decision in `Design.md`, changes the tree and shows you the pages; a long run goes through the driver (`pair run`); the driver audits what the session committed. Give it a question and hours and it explores: one trial after another, each launched, scored and booked by the driver. |
| `[loop] <goal>` | The Goal Setter | Do. A goal written with you → experiments until reached or impossible → you sign off. |
| `[retro]` | The Coach | Improve. Review journals; tune the framework and your habits. |

## The North Star

| File | What it is | Who writes it |
|---|---|---|
| `Concept.md` | The direction — vague and aspirational on purpose. "Raise the model on PinchBench." What you want and what must never happen; how it works is `Design.md`. | You, in `[init]` / `[discuss]` |
| `Design.md` | What the system does now, as you decided it: one page, a row per component (`open` / `decided` / `deferred`). A decided row binds what is built, never whether a simpler way may be measured beside it; the driver marks which are built. | You, in `[init]` / `[discuss]` |
| `Goal.md` | What you want reached now, and how you will know: "+0.02", "verify this claim either way", "100 PDFs converted, I check 3". Frozen. | You, with the Goal Setter |
| `Experiment.md` | One experiment toward the goal: the unknown it answers, what each outcome would mean, its criteria. | The Strategist |
| `Findings.md` | What the project knows now: Known, Ruled out, Open, History. | The driver, from each experiment's close-out |
| `Architecture.md` | The shared system: a component enters when a second experiment reuses it. | The Planner |

## What You Look At

Two pages in `views/`, rebuilt at every experiment's close-out and by
`python3 .claude/driver/loop.py view`:

- **`views/status.html`** — how good the output is now beside the
  simplest way to make it, where the goal stands, your design and which
  rows are built, the experiments, what Findings holds.
- **`views/example.html`** — one real input going through the system
  end to end, written by the project's own `scripts/example.sh`: what
  each stage did, where sources disagree, what reaches you. A user
  interface is shown as its user would see it, a screenshot per step.

## The Ruler Comes First

Until a command scores an output, nobody can say which way is better —
you only learn that the work was done. So a project's first goal builds
its **ruler** and nothing else, and puts the simplest way's number on it
(the whole input to the best model, untuned). Every later number is read
beside that one.

```bash
python3 .claude/driver/loop.py ruler set --main=label_acc --noise=0.01 \
    -- python3 scripts/score.py {out}
python3 .claude/driver/loop.py ruler score --as=simplest "one call, no prompt" out/simple
python3 .claude/driver/loop.py ruler          # every score, and what it meant
```

The command gets one output directory in place of `{out}` and prints a
JSON object of numbers. `--main` is the one that decides, `--noise` how
far two scores of the same thing lie apart. Change the script or its
references and older scores no longer compare. The rows are the
driver's, in `journal/scores.jsonl`.

A **goal says which number it moves** (`"moves"` in its Contract): a
number the ruler prints, from where it reads now; the thing `Concept.md`
names that it delivers; the ruler itself; or one sentence of yours for
why it moves nothing. The driver checks the answer before it buys a
review, and the final evaluation opens with it. When the scoreboard
already holds the number you want, it asks what the goal adds — the same
number on unseen data, or a way you keep for a reason of your own.

**"Which way wins?" is not a goal.** As one, every idea pays for a plan,
tickets and audits. Give a pair session the question and the hours:

```
You:     [pair] explore: does a second look at each page help? 4 hours,
         Qwen and Opus, at most $20
Agent:   [pair start --explore … --hours=4; runs the simplest way, then
          one difference at a time: pair run --try "…" -- … {out}]
         "#7 two looks: 0.655, same as #5 (noise 0.01). Next: the
          second look sees the first one's answer."
```

It ends with one audit that scores the best and the simplest again, and
takes a number that was not earned off the scoreboard. What won is a
lead; a short goal confirms it on data no trial saw.

**Inside a goal the driver keeps the books.** An experiment names the
directory it fills (`"score": "results/e3/out"`): the driver runs the
ruler on it, writes `results/e3/out.json` and books the row, and no
ticket may touch what the ruler is made of. `Goal.md` reads the
experiments' own files (`"source": "results/*/out.json"`, the newest
finished one), so nothing has to gather and publish. The final
evaluation asks you at most three questions — the ones whose answer
changes what happens next — and lists the rest, the hook's refusals
among them, as disclosed.

## How a Goal Runs

```
[loop] <goal>
  │
  ├─ Ask phase (interactive): what Findings learned since you last
  │  looked → the goal with you: reached, impossible, budgets, models,
  │  what you will inspect at the end → Goal.md, frozen
  │
  └─ driver (.claude/driver/loop.py — a state machine, not a model)
       Strategist → Experiment.md (answers an Open entry)
                  or "reached" / "impossible" → an Evaluator confirms
         ↓
       Planner → Evaluator contract review → the gate clears itself
         ↓        (your own change or run: no Strategist, no review)
       per ticket: Generator → trial → output gate + criteria gate
                   → Evaluator → PASS · RETRY ≤3 · REPLAN · ESCALATE
         ↓
       close-out: what it taught → Findings.md; your pages; a digest
         ↓        to your phone
         ↓
       next experiment … until Goal.md's `reached` reads green, a
       declaration is confirmed, or the goal's budget is spent
         ↓
       final evaluation: journal/goal-*.md → you sign off in your words
```

**You are at the front and at the end, nowhere in between.** The one
exception is a machine that cannot continue — a dead host, a lapsed
login, a full disk — which alerts you and resumes on `start`. Budgets
are circuit breakers that bite without you watching: per goal
(`max_usd`, `max_experiments`) and per experiment. Each record says
where the time went: trials against driver runtime, each role's hours,
and the GPU's mean utilisation during trials (machine-wide). Timestamps
are on the project's clock (`.claude/cdd.json`, else the system's).

Full protocol: `.claude/rules/loop-protocol.md`. Authority matrix:
`.claude/rules/phase-authority.md`. Ticket format:
`.claude/rules/task-ticket-format.md`.

## Setup

**Prerequisites:** Claude Code or Cursor with a Claude account; git
with `user.name` / `user.email` set; for `[loop]`, Python 3 (standard
library only), git `worktree`, and the Claude Code CLI on `PATH`.

```bash
mkdir my-project && cd my-project && git init
# Copy CLAUDE.md, .claude/ and skills/ into the project root — all three
printf 'logs/\njournal/traces/\n' >> .gitignore
python3 .claude/driver/test_loop.py      # the driver's own suite, offline
```

Then open Claude Code in the project and type **`[init]`**. It talks
the direction through with you, writes `Concept.md`, `.claude/cdd.json`
and an empty `Findings.md`, and checks every CLI. On an existing CDD
project it migrates the core documents instead: Concept back to a
direction, what the journals learned into Findings, Architecture back
to the shared system — every original copied to `docs/archive/` first.

`.claude/settings.json` wires two hooks that Claude Code asks you to
approve on first run: `PreToolUse → enforce_authority.py` (the authority
matrix, mechanically enforced — do not remove it) and
`SessionEnd → archive_transcript.py` (optional transcript archive to
`journal/traces/`, Claude Code only).

### Project defaults: `.claude/cdd.json`

`timezone`, and the default `models` / `effort` per role and `budgets`
the Ask phase proposes. Every key is optional, `Goal.md` overrides each
one, and an upgrade never touches the file. `loop.py init` at a
terminal asks for each key (Enter keeps the value shown, `-` clears
one; `--yes` asks nothing), updates the file key by key, writes the
driver's lines into `.gitignore`, and checks every CLI the way `start`
will, exiting 1 on a `NOT READY` line.

`language` is what you read: every role writes its prose in it
(Findings, summaries, records), while field names, JSON keys and
verdict words stay as the driver parses them. `forbid_read`,
`forbid_write` and `forbid_text` are the project's own lists — what no
agent may read, write or send, whatever the goal. The hook holds them
in **every** session of the project, interactive ones included, from
the moment `loop.py init --forbid-read data,private` writes them; a
`Goal.md` adds to them and cannot remove from them. One plain path per
entry is enough: no tool may read or list it and no command may name it,
however it is spelled, except to run a program on it (`python3
scripts/score.py data/private`). `init` and `check` try each path on the
hook and say which one holds nothing.

```json
{
  "timezone": "Europe/Berlin",
  "language": "Traditional Chinese (Taiwan)",
  "forbid_read": ["data", "private"],
  "ruler": {"command": "python3 scripts/score.py {out}", "main": "label_acc", "better": "higher", "noise": 0.01},
  "models": {"evaluator": "claude-opus-5-5", "evaluator_audit": "claude-sonnet-5-5"},
  "effort": {"generator": "medium"},
  "budgets": {"max_wall_hours": 24, "max_iterations": 20}
}
```

### Roles on Cursor or Antigravity

Write a role's model as `cursor:<model>` or `agy:<model>`, exactly as
`agent --list-models` / `agy models` print it, e.g.
`"evaluator": "cursor:grok-4.7-high"`, `"evaluator_audit":
"agy:gemini-4-hydrogen-high"`. A panel of evaluators from several
families — `"panel": ["claude-opus-5-5", "cursor:grok-4.7-high",
"agy:gemini-4-hydrogen-high"]` under `models` — reviews the five
decisions that matter, in parallel (`loop-protocol.md`). Then
`loop.py init --tools claude,cursor,agy` writes, and you commit:

- `.cursor/hooks.json` — the authority hook with `"failClosed": true`.
  Cursor also runs Claude's `.claude/settings.json` hooks but ignores
  their `onFailure`, so a crashed hook would let a write through; that
  call now stands aside for this one.
- `.agents/hooks.json` — the same hook for agy, which reads its answer
  from stdout.
- `AGENTS.md` — a pointer to `CLAUDE.md` (appended to yours if you
  have one).

The driver checks the wiring and runs the hook as each CLI calls it
before anything starts. Neither CLI reports cost, so those sessions
show `$0.00 (unmetered)` and every experiment then needs
`budgets.max_iterations`; Cursor takes effort from the model ID, agy
from `--effort`; no Tier-2 trace is archived.
`.claude/driver/cli_contract.sh cursor|agy` re-measures all of this
after a CLI upgrade.

## Running a Goal

```
You:     [loop] Verify the paper's claim that X improves Y on
         Gemma-4-e2b-it.
Agent:   [shows what Findings learned since your last sign-off; asks
          what counts as verified, what as refuted, the budget, the
          models, what you will judge at the end, by what rule, on
          what screen, with a few worked examples]
         "The goal is reached when an experiment shows the effect or
          rules it out at the pre-registered power; it stops at $150
          or 6 experiments; at the end I ask you to inspect 2
          transcripts. Nothing else decides it. Correct?"
You:     yes
Agent:   [writes Goal.md; runs `loop.py start`: worktree + driver]
Driver:  experiment 1 (reproduce the baseline): done — K3 baseline 0.41
         experiment 2 (the claimed setting): answered — X2 no effect
         at n=400 … goal_finished: impossible, confirmed by the
         Evaluator — read journal/goal-….md
You:     [read the page, inspect the 2 transcripts it chose]
         python3 .claude/driver/loop.py signoff accept "refuted on
         this model; the paper's setting differs in batch size"
```

Driver commands: `review-goal` (`--accept G<n> "<why>"`), `start`,
`stop`, `status`, `check`,
`findings`, `view`, `ruler` (`set`, `score`), `next [--change | --run]
"<what>"`, `end-experiment "<why>"`, `pair start [--explore]` / `pair
run [--try "<what>"] -- <command>` / `pair wait` / `pair kill` / `pair
end`, `pause-after "<ticket>"`,
`note "<text>"`, `signoff`, and
`approve` / `reject "<why>"` for a goal that asked for a human gate on
its first plan (`"human_gate": "first-plan"` — for constraints no
close-out can undo). `loop.py --help` lists every command and option.
The forbid lists (`Goal.md`'s and `.claude/cdd.json`'s) are enforced
by the hook for every session.
**Upgrading from 8.3.x:** `.claude/settings.json` is yours and is not
overwritten, so add `Read|Grep|NotebookRead` to its PreToolUse matcher
yourself; the driver refuses a goal with `forbid_read` until you do. Copy
`.claude/driver/notify.sh.example` to `notify.sh` for push
notifications: `experiment_done`, `goal_finished`, `machine_stopped`
and `goal_redirect` (the Strategist found the direction wrong, an
Evaluator agreed: change `Goal.md`, `review-goal`, `start`) are the ones
you read; `start` refuses without it unless you pass `--no-push`.
**Upgrading from an earlier 8.4 preview:** a goal already running goes
on as it was; the next one needs `moves`. Before it, set the ruler,
delete the `Design.md` rows that no longer hold, move any method out of
`Concept.md`, and write each forbidden path once, plainly: the hook
holds every spelling of it.

## File Structure

```
your-project/
├── CLAUDE.md                 ← Router (auto-loaded by Claude Code & Cursor)
├── .claude/
│   ├── settings.json         ← PreToolUse (authority) + SessionEnd (trace) hooks
│   ├── agents/cdd-*.md       ← Strategist / Planner / Generator / Evaluator
│   ├── driver/loop.py        ← The deterministic driver (ruler.py, views.py; tests/, run by test_loop.py)
│   ├── hooks/                ← enforce_authority.py, archive_transcript.py
│   └── rules/                ← loop-protocol, principles, governance,
│                                phase-authority, task-ticket-format, …
├── skills/mode-*/SKILL.md    ← init, loop, discuss, retro, and the experiment-type skills
├── Concept.md, Findings.md   ← the direction and what is known
├── Architecture.md, README.md← the shared system
├── docs/                     ← User-maintained reference docs (+ archive/)
├── journal/                  ← Experiment records, goal-*.md final evaluations (traces/ gitignored)
├── logs/                     ← latest.log, driver.log, denials.log, bash-writes.log (gitignored)
└── Goal.md, Experiment.md, Plan.md   ← ephemeral, archived in journal/raw/
```

## Improving the Framework (this repo)

The framework repo is itself a CDD project: retros and feedback from
real projects go into `journal/`, `[retro] all` surfaces patterns, and a
Maintainer session applies accepted recommendations, bumps the version
and tags a release. Deployed projects upgrade by diffing tags
(`git diff v8.3.3..v8.4.0-preview.16 -- CLAUDE.md .claude/ skills/`) and
re-copying — never by patching template files in place. Git history is
the changelog. Playbook: [`MAINTENANCE.md`](MAINTENANCE.md).

## License

Open for personal and commercial use. Attribution appreciated.
