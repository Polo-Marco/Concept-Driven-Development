#!/usr/bin/env bash
# Set up a throwaway CDD project for a real end-to-end [loop] test.
#
#   ./toy-loop.sh [framework-repo] [target-dir]
#
# Defaults: framework = ~/Documents/Claude/Projects/Concept-Driven-Development
#           target    = ~/cdd-toy
#
# Deliberately tiny: no network, no GPU. The point is to exercise the
# PLUMBING of a goal (8.4.0-preview): Goal.md -> Strategist -> experiment
# (planner -> contract review -> self-clearing gate -> generator ->
# evaluator -> commit -> final audit) -> close-out into Findings.md ->
# the Goal's `reached` criteria -> final evaluation -> sign-off. A
# `build` goal, reached in one or two experiments.
#
# Cost: the 8.3.x single-loop toy measured ~$3-9 at sonnet tiers; a goal
# adds a Strategist, a close-out and a goal-level audit per experiment.
# The budget below is a cap, not a measurement; record the measured
# figure here after the first run.
set -euo pipefail

FW="${1:-$HOME/Documents/Claude/Projects/Concept-Driven-Development}"
DIR="${2:-$HOME/cdd-toy}"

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
# v8.1.8: this copied .claude/ alone, so the toy had no mode skills and
# no root CLAUDE.md -- the Planner fell back to task-ticket-format.md
# (legal, and it said so) and the smoke test never once exercised the
# mode-skill path, which is the part that shapes tickets. It proved the
# driver, not the framework (journal/retro-20260731-toy-816.md, problem
# 5).
cp -r "$FW/.claude" "$DIR/.claude"
cp -r "$FW/skills" "$DIR/skills"
cp "$FW/CLAUDE.md" "$DIR/CLAUDE.md"
# preview.6: the toy scripts are the maintainer's, not the toy's:
# toy_experiment.sh carries the experiment toy's harness source.
rm -f "$DIR"/.claude/driver/toy_*.sh
cd "$DIR"

cat > Concept.md <<'EOF'
# Concept — wordfreq

## Direction
A small, correct command-line tool that counts word frequencies in a
text file.

## Why
A throwaway project whose only purpose is to exercise the CDD loop end
to end with real model sessions.

## Not doing
Packaging, configuration, a library API.
EOF

# preview.9: the owner's decided design. Two rows to build, one left
# open; the loop must mark the built ones itself and deliver the
# example (scripts/example.sh -> views/example.html).
cat > Design.md <<'EOF'
# Design — wordfreq

What the tool does now, in the owner's words.

| Component | Now | Why | Status |
|---|---|---|---|
| counter | lower-cases the text, splits on anything that is not a letter, counts each word | the owner's choice | decided |
| cli | prints the ten most frequent words, most frequent first, ties in alphabetical order | the owner's choice | decided |
| output format | plain text, or JSON as well | not decided | open |
EOF

cat > Architecture.md <<'EOF'
# Architecture

## Overview
One Python package, `src/wordfreq/`, with no third-party dependencies.
`counter.py` holds the pure logic; `cli.py` is a thin argparse wrapper
over it. Tests live in `tests/` and run under `python3 -m unittest
discover -s tests` -- stdlib only, so the toy needs nothing installed.
A small script writes the run's metrics to `results/metrics.json` so the
loop's success criteria can be checked off disk.

## Components
- `src/wordfreq/counter.py` — `count_words(text: str) -> dict[str, int]`
- `src/wordfreq/cli.py` — reads a file path, prints the top N words
- `scripts/report.py` — runs the suite, writes `results/metrics.json`
  (counts passing tests via `unittest`, exercises the CLI once)

## Data
`results/metrics.json` is a flat object:
`{"tests_passed": <int>, "cli_ok": <0|1>}`
EOF

cat > Goal.md <<'GOALEOF'
# Goal: a working wordfreq CLI with tests

Build the CLI the Concept describes, with tests, and have every run
report its results to a file the driver can check. This serves the
whole direction: it is the first and only thing the toy is for.

## Reached
`tests_passed >= 3`, `tests_failed == 0` and `cli_ok == 1` in
`results/metrics.json`. `cli_ok` is 1 only when the CLI, run on a file
holding the sample below, prints exactly the expected lines. That file
is the goal's pointer: each experiment writes its own record under
`results/<experiment>/` and also refreshes `results/metrics.json`.

Sample text: `The cat and the dog. The DOG, the cat!`
Expected output, one word and its count per line: `the 4`, `cat 2`,
`dog 2`, `and 1` (most frequent first, ties in alphabetical order).
JSON output (the open row of Design.md) is not part of this goal.
`tests_failed` is failures plus errors of ONE
`python3 -m unittest discover -s tests` run on the final tree, and
`tests_passed` is that run's tests minus those and skips.

## Impossible
Not expected: the toy uses only the standard library. Stop at the
budget.

## Constraints
Standard library only; no network; nothing installed. Scratch under
/tmp is allowed.

## Human effort
Read the final evaluation, then open `views/example.html` (about one
minute). The rule: the page shows the sample text, each word's count
and the CLI's printed lines, and the printed lines are the expected
ones above. Worked example: `the 4` first, then `cat 2` before `dog 2`
(a tie, alphabetical), then `and 1` passes; `dog 2` before `cat 2`
fails.

## Environment
probe: `python3 -V` -> Python 3.12 or later on this host.

## Contract
```json
{
  "goal": "wordfreq CLI with tests, end to end",
  "moves": {"deliverable": "command-line tool that counts word frequencies"},
  "budgets": {"max_usd": 20, "max_experiments": 3, "max_wall_hours": 3},
  "reached": [
    {"metric": "tests_passed", "op": ">=", "value": 3,
     "source": "results/metrics.json"},
    {"metric": "tests_failed", "op": "==", "value": 0,
     "source": "results/metrics.json"},
    {"metric": "cli_ok", "op": "==", "value": 1,
     "source": "results/metrics.json"}
  ],
  "forbid_text": ["pip install", "pip3 install", "uv pip", "uv add",
                  "curl ", "wget "],
  "human_effort": "read the final evaluation and open views/example.html, about one minute",
  "human_display": ["the sample text", "each word's count",
                    "the CLI's printed lines"],
  "models": {"strategist": "claude-sonnet-5-5", "planner": "claude-sonnet-5-5",
             "generator": "claude-sonnet-5-5", "evaluator": "claude-sonnet-5-5"},
  "effort": {"strategist": "medium", "planner": "medium",
             "generator": "medium", "evaluator": "medium"}
}
```
GOALEOF

# journal/traces/ is Tier-2 raw transcripts: large, possibly sensitive,
# and gitignored by governance.md §6. The toy omitted it and committed
# 1.2 MB of session traces across run 4's three commits -- found by that
# run's own final provenance audit, which is the check that is supposed
# to catch exactly this.
printf 'logs/\napprovals/\njournal/traces/\n__pycache__/\n*.pyc\n.venv/\n' \
  > .gitignore
mkdir -p logs results

git init -q .
python3 .claude/driver/loop.py findings init >/dev/null
python3 .claude/driver/loop.py findings add open \
  "Does a stdlib-only CLI pass three named test cases and run once on a sample file?" >/dev/null
git add -A
git rm -q --cached Goal.md   # the user's goal is not committed
git commit -qm "toy project: concept, architecture, findings, machinery"

echo
echo "Toy project ready at $DIR"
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
