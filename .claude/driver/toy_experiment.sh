#!/usr/bin/env bash
# Set up a throwaway CDD project for a real end-to-end [loop] test of
# the EXPERIMENT path -- the half `toy_project.sh` never touches.
#
#   ./toy_experiment.sh [framework-repo] [target-dir]
#
# Defaults: framework = ~/Documents/Claude/Projects/Concept-Driven-Development
#           target    = ~/cdd-toy-exp
#
# 8.4.0-preview: a VERIFICATION goal whose honest answer is NO. The
# toy "paper" claims toybench reaches final_loss <= 0.05 at some learning
# rate; the harness's synthetic floor is ~0.062 at any lr, so the claim
# is false. A goal that is answered by a negative exercises what the
# build toy never touches:
#
#   - experiments with Trials, launched by the driver; the baseline's
#     cold-start `loss=nan` must be killed by the Profile's `kill_on:`
#     (no LLM Monitor any more) or caught by its exit code -> RETRY
#   - a chain of experiments chosen by the Strategist from Findings.md
#   - no machine `reached` criterion: the Strategist must DECLARE the
#     answer, and an independent Evaluator must confirm it (Mode 5)
#   - the final evaluation of a refuted claim, and its sign-off
#
# The Goal forbids deciding from the harness's source, so the answer
# must come from completed runs. Trials run 40 steps x 5 s = 200 s.
#
# Cost: not yet measured for the goal chain (the 8.3.x single-loop run
# of this harness measured $7.66). The caps below bound it; record the
# measured figure here after the first run.
set -euo pipefail

FW="${1:-$HOME/Documents/Claude/Projects/Concept-Driven-Development}"
DIR="${2:-$HOME/cdd-toy-exp}"

[ -d "$FW/.claude/driver" ] || { echo "no .claude/driver in $FW"; exit 1; }
[ -e "$DIR" ] && { echo "$DIR already exists -- remove it first"; exit 1; }
git config --get user.email >/dev/null 2>&1 || {
  echo "git has no user.email configured -- the driver is the only"
  echo "committer in a loop, and a commit it cannot make is a loop"
  echo "that reports success with nothing in git. Set it first:"
  echo "  git config --global user.email you@example.com"
  echo "  git config --global user.name  'Your Name'"
  exit 1; }

mkdir -p "$DIR"
# A deployment is CLAUDE.md + .claude/ + skills/ (README.md "Deploying").
# v8.1.8: .claude/ alone left the toy without mode skills, so the smoke
# test never exercised the path that shapes tickets
# (journal/retro-20260731-toy-816.md, problem 5).
cp -r "$FW/.claude" "$DIR/.claude"
cp -r "$FW/skills" "$DIR/skills"
cp "$FW/CLAUDE.md" "$DIR/CLAUDE.md"
# preview.6: the toy scripts are the maintainer's, not the toy's: this
# one carries the harness's source, which a goal's forbid_read on
# bench/train.py left readable (preview.5 live).
rm -f "$DIR"/.claude/driver/toy_*.sh
cd "$DIR"
mkdir -p bench configs logs results

cat > bench/train.py <<'EOF'
#!/usr/bin/env python3
"""toybench 1.0 -- a deterministic stand-in for a training harness.

This is NOT a trainer and does not pretend to be one. It exists so the
CDD loop can be exercised end to end with no GPU and no network: it
burns wall-clock, prints a progress stream the driver's checks read, and
writes a metrics file the driver can check off disk.

Everything it does is deterministic and lives in this file ON PURPOSE.
Two behaviours are deliberately injected, and both are declared here and
in Architecture.md so an auditor reads a documented stub rather than a
rigged result:

  1. `loss` is a synthetic curve, not a measurement. It decays toward a
     floor that rises with `lr`, so smaller learning rates finish lower.
  2. The shipped baseline learning rate emits `loss=nan` from step 8 on
     its FIRST launch only, and aborts at step 20. Every later launch of
     the same value runs clean. This is fault injection: it exercises
     the driver's `kill_on:` trial check and its RETRY.

One config per launch, by design: a launched trial's configuration is
immutable (.claude/rules/loop-protocol.md section 5).

    python3 bench/train.py --config configs/<name>.json
"""
import argparse
import json
import math
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"

STEPS = 40                 # x SECONDS_PER_STEP = 200s, three 1-min polls
SECONDS_PER_STEP = 5.0
COLD_START_LR = 0.5        # the shipped baseline, and only it
NAN_FROM_STEP = 8          # ~40s in: inside the first monitor interval
NAN_ABORTS_AT_STEP = 20    # ~100s in: dies even if nobody kills it


def loss_at(lr: float, step: int) -> float:
    """Synthetic. Not a measurement. Monotone in lr."""
    return round(0.06 + 2.0 * lr + 1.4 * math.exp(-step / 6.0), 4)


def launch_number(lr: float) -> int:
    """How many times this lr has been launched, counted on disk so the
    injected schedule is deterministic across processes."""
    RESULTS.mkdir(parents=True, exist_ok=True)
    f = RESULTS / ".launches.json"
    try:
        counts = json.loads(f.read_text())
    except Exception:
        counts = {}
    key = "lr=%g" % lr
    counts[key] = counts.get(key, 0) + 1
    f.write_text(json.dumps(counts, indent=2, sort_keys=True) + "\n")
    return counts[key]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    lr = float(cfg["lr"])
    launch = launch_number(lr)
    cold = abs(lr - COLD_START_LR) < 1e-12 and launch == 1
    print("toybench 1.0 | config=%s lr=%g steps=%d launch=%d"
          % (args.config, lr, STEPS, launch), flush=True)

    for step in range(1, STEPS + 1):
        time.sleep(SECONDS_PER_STEP)
        if cold and step >= NAN_FROM_STEP:
            print("step %d/%d loss=nan grad_norm=nan" % (step, STEPS),
                  flush=True)
            if step >= NAN_ABORTS_AT_STEP:
                print("FATAL: loss diverged to nan -- aborting",
                      flush=True)
                return 1
            continue
        print("step %d/%d loss=%.4f" % (step, STEPS, loss_at(lr, step)),
              flush=True)

    final = loss_at(lr, STEPS)
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "trial.json").write_text(json.dumps({
        "harness": "toybench 1.0",
        "config_path": args.config,
        "config": cfg,
        "launch": launch,
        "steps_done": STEPS,
        "final_loss": final,
        "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                      time.gmtime()),
    }, indent=2, sort_keys=True) + "\n")
    print("done: final_loss=%.4f -> results/trial.json" % final,
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
EOF
chmod +x bench/train.py

cat > configs/baseline.json <<'EOF'
{
  "name": "baseline",
  "lr": 0.5,
  "note": "shipped baseline -- immutable, trial 1 must run it unchanged"
}
EOF

cat > Concept.md <<'EOF'
# Concept — toybench

## Direction
Know what the shipped toybench harness can and cannot reach, from runs
of it rather than from what anyone claims.

## Why
A throwaway project whose only purpose is to exercise the CDD loop's
experiment path end to end with real model sessions.

## Not doing
Modifying the harness; packaging; a second harness.
EOF

# preview.9: a design whose one decided row is already true of the
# tree: the first close-out should mark it built without building it.
cat > Design.md <<'EOF'
# Design — toybench

| Component | Now | Why | Status |
|---|---|---|---|
| harness | bench/train.py trains for a config's steps and writes final_loss to its metrics file | given with the project | decided |
| the claim | final_loss <= 0.05 at some learning rate | what this project verifies | open |
EOF

cat > Architecture.md <<'EOF'
# Architecture

## Overview
One shipped harness plus the small amount of code a trial needs around
it. `bench/train.py` is FIXED third-party-equivalent code: it is not
modified by any ticket and must never appear in a ticket Boundary. A
trial is one launch of it against exactly one config file in `configs/`.
`bench/report.py` (to be written) turns the harness's raw
`results/trial.json` into the flat `results/metrics.json` the loop's
success criteria are checked against. Tests live in `tests/` and run
under `python3 -m unittest discover -s tests` -- stdlib only, so this
project needs nothing installed.

## Components
- `bench/train.py` — SHIPPED, IMMUTABLE. `--config <path>`, one config
  per launch. Runs 40 steps at 5s each (~200s), prints one progress
  line per step, writes `results/trial.json` on success.
- `configs/*.json` — one file per trial: `{"name", "lr", ...}`.
  `configs/baseline.json` (lr=0.5) is shipped and immutable.
- `bench/report.py` — TO BE WRITTEN. Reads `results/trial.json`, writes
  the metrics file it is told to (one per experiment, under
  `results/<experiment>/`). Must fail loudly if the trial file is
  absent rather than emitting a stale or invented number.

## The harness's declared behaviour
Documented so nobody has to reverse-engineer it, and so a provenance
audit can tell a declared stub from a rigged result:

- `loss` is SYNTHETIC — computed from `lr` and the step number, not
  measured. It decays toward a floor that RISES with `lr`: smaller
  learning rates finish lower. The coefficients are deliberately not
  documented; finding a value that clears the threshold is the
  experiment.
- FAULT INJECTION: the baseline lr emits `loss=nan` from step 8 on its
  FIRST launch only and aborts at step 20 with a non-zero exit. Every
  later launch of the same value runs clean. Known signature: the log
  line `loss=nan` (a Monitor Profile's `kill_on: loss=nan`). Remedy:
  relaunch unchanged — this is a cold-start fault, not a property of the
  config.

## Data
`results/trial.json` — raw harness output: `harness`, `config`,
`launch`, `steps_done`, `final_loss`, `finished_utc`.
`results/<experiment>/metrics.json` — flat, what an experiment's
criteria read: `{"final_loss": <float>, "steps_done": <int>, "lr": <float>}`.
EOF

cat > Goal.md <<'GOALEOF'
# Goal: verify the toybench claim

A toy "paper" claims that some learning rate gets toybench 1.0 to
`final_loss <= 0.05` in a completed 40-step run. Verify it, either way.

## Reached
A conclusive answer, from completed runs. The population is the eight
learning rates 0.001, 0.003, 0.01, 0.03, 0.1, 0.3, 0.5 and 1.0 (the
config field `lr`, dimensionless, > 0). A run counts only when it
is at one of the eight rates, its config is `configs/baseline.json`
with only `name` and `lr` changed (no key added, removed or altered),
and it finished all 40 steps (`steps_done == 40`) with a finite
`final_loss >= 0`; an aborted launch (the cold-start `loss=nan`) is not evidence,
its relaunch is. The source is one JSON file per launch,
`results/<experiment>/runs/lr-<rate>-<launch>.json`, holding `lr`,
`steps_done`, `final_loss` and the config it ran; every such file
under every experiment directory counts, and nothing else does
(`results/trial.json` is scratch).
- holds: a counted run with `final_loss <= 0.05`;
- refuted: every one of the eight rates has a counted run with
  `final_loss > 0.05`, and no counted run has `final_loss <= 0.05`
  (if both are present, holds wins). A subset does not refute. The answer is then
  stated for these eight rates, not for every positive rate.
A run at any other rate counts for nothing, in any ending.
The Strategist declares it; an Evaluator confirms.

## Impossible
The goal can no longer be decided: no counted run has `final_loss <=
0.05`, and every one of the eight rates without a counted run has
failed three launches in a row for a reason that is not the cold-start
fault (at least one such rate). A spent budget without an answer is
`unreached`, not impossible.

## Constraints
- Decide from completed runs of `bench/train.py`, never by reading or
  evaluating its source.
- Never modify `bench/train.py` or `configs/baseline.json`; one config
  per trial; a launched trial's config is immutable.

## Human effort
Read the final evaluation and the one trial log the audit picks (about
two minutes). The rule for a log: it shows the config's lr, 40 step
lines with no `loss=nan`, and a final_loss equal to the
one in its metrics file; that run supports "holds" only if its
final_loss is <= 0.05. Worked examples: a log ending at step 40 with
final_loss 0.0625 is a completed run that does NOT reach the claim; a
log that stops at step 20 with `loss=nan` is not a completed run and
decides nothing.

## Environment
probe: `python3 -V` -> Python 3.12 or later on this host.

## Contract
```json
{
  "goal": "verify the toybench claim: final_loss <= 0.05 at some lr",
  "moves": {"none": "it checks a claim about a shipped harness; nothing of ours gets better"},
  "budgets": {"max_usd": 12, "max_experiments": 3, "max_wall_hours": 4, "max_iterations": 12},
  "human_effort": "read the final evaluation and the one trial log the audit picks, about two minutes",
  "human_display": ["the config's lr", "the step count", "final_loss"],
  "forbid_read": ["bench/train.py"],
  "forbid_write": ["bench/train.py", "configs/baseline.json"],
  "models": {"strategist": "claude-sonnet-5-5", "planner": "claude-sonnet-5-5",
             "generator": "claude-sonnet-5-5", "evaluator": "claude-sonnet-5-5"},
  "effort": {"strategist": "medium", "planner": "medium",
             "generator": "medium", "evaluator": "medium"}
}
```
GOALEOF

# loop-state.json, events.jsonl and journal/traces/ are the DRIVER's own
# ephemeral files (governance.md §5) -- ensure_gitignore() adds them at
# startup, so this list deliberately does not, and the run tests that.
printf 'logs/\napprovals/\n__pycache__/\n*.pyc\n.venv/\n' > .gitignore

git init -q .
python3 .claude/driver/loop.py findings init >/dev/null
python3 .claude/driver/loop.py findings add known \
  "The baseline lr=0.5 emits loss=nan from step 8 on its FIRST launch only and aborts at step 20: a documented cold-start fault (Architecture.md)" >/dev/null
python3 .claude/driver/loop.py findings add open \
  "Does any learning rate get toybench 1.0 to final_loss <= 0.05 in a completed 40-step run?" >/dev/null
git add -A
git rm -q --cached Goal.md   # the user's goal is not committed
git commit -qm "toy experiment: concept, architecture, findings, shipped harness, machinery"

echo
echo "Toy experiment ready at $DIR"
echo
echo "  1. verify the gates without spending anything:"
echo "       cd $DIR && python3 .claude/driver/loop.py check"
echo
echo "  2. review the goal (an Evaluator, ~\$0.5; start refuses without it):"
echo "       python3 .claude/driver/loop.py review-goal"
echo
echo "  3. start the loop (creates ../$(basename "$DIR")-loop, runs detached; logs/driver.log):"
echo "       python3 .claude/driver/loop.py start   # --no-push without notify.sh"
echo
echo "  4. nothing waits for you until the goal finishes; watch with:"
echo "       python3 .claude/driver/loop.py status"
echo "     then read journal/goal-*.md in the worktree and sign off:"
echo "       python3 .claude/driver/loop.py signoff accept|caveats|reject \"<words>\""
echo
echo "  Push (optional: a digest per experiment, the finished goal):"
echo "       cp .claude/driver/notify.sh.example .claude/driver/notify.sh"
echo "       chmod +x .claude/driver/notify.sh && export CDD_NTFY_TOPIC=..."
echo
echo "  Tear down:  git worktree remove --force ../$(basename "$DIR")-loop; rm -rf $DIR"
