#!/usr/bin/env python3
"""Offline self-test for the CDD loop driver and hook.

No API key, no network, no `claude` login required. Every model call is
replaced by a stub, so the whole state machine runs in milliseconds.
This is the M1/M2-equivalent gate for the driver's deterministic half —
the half where all of v8.0's known defects lived.

    python3 .claude/driver/test_loop.py          # all suites
    python3 .claude/driver/test_loop.py -v       # verbose

What it covers, and which v8.0 defect each case pins down:

  check_criteria      fail-closed on missing/corrupt source, absent
                      metric, uncomparable types; nested `metrics{}`
  validate_goal       a contract with no machine-checkable criterion,
                      an unknown operator, missing budgets
  preflight           exit-code gating; abort before any model call
  budget_exceeded     max_usd  (8.0: metered, never enforced)
  run_trial           GPU-hours billed from trial start, not last poll
                      (8.0: t0 reset every poll -> cap never tripped);
                      a killed crash-class trial returns False
                      (8.0: returned True -> Evaluator scored a
                      truncated run)
  contract review     missing/corrupt verdict.json -> REVISE, not OK
                      (8.0: defaulted to "OK", fail-open safety gate)
  machinery           refuse to start when parts are missing or the
                      PreToolUse hook is unwired
  state machine       PASS / RETRY->PASS / regression / final gate
  trial exit code     a self-inflicted non-zero exit is not a
                      completed trial (8.1 covered only driver-caused
                      exits, so a crash was graded as output)
  spend accounting    spent_usd survives a phase-level save, so max_usd
                      is a real cap (8.1: claude() saved a private copy
                      that the next save(STATE, st) wiped)
  field()             multi-line ticket fields kept whole (8.1: `(.+)$`
                      dropped every line but the first, silently
                      disarming a multi-line Monitor Profile)
  approve             targets the pending gate and refuses when none is
                      (8.1 touched both flags; an early approve was a
                      silent no-op)
  ticket marking      the driver's own [x] keeps the heading parseable
                      (8.1: a finished ticket vanished from tickets())
  git_commit          a refused or empty commit returns "" instead of
                      the previous sha, and a PASS that did not land in
                      git escalates rather than marking the ticket done
  start               one command makes the worktree, pins
                      CLAUDE_PROJECT_DIR and launches under tmux; refuses
                      to run a second driver for the same goal
  status              renders ticket progress, criteria, budgets vs caps
                      and a pending gate instead of raw JSON
  auth gate           an unauthenticated `claude` CLI aborts gate 1
                      instead of failing as "contract review twice"
  find_loop           status/approve resolve the worktree that holds
                      the loop, so they work from the primary tree too
  observability       one heartbeat event per model session, a ticket
                      count after planning, and a driver-alive line in
                      status (8.1: loop_start to human gate was silent)
  Boundary parsing    a Boundary written as markdown (the form the
                      Planner actually emits) still matches real paths,
                      and the tolerance is not a pass-all (8.1: every
                      entry kept its backticks, so a non-empty Boundary
                      matched nothing — a silent global write ban that
                      escalated the first real loop on ticket 1)
  Trial quoting       a backticked Trial reaches Popen as a bare
                      command, not as command substitution
  plan parsing        a ticket heading at any level parses, the done
                      marker keeps that level, and a field stops at the
                      next heading (8.1.3: pinned to `###`, so a `##`
                      plan parsed as zero tickets)
  unparseable plan    "cannot read" is not "finished" — it escalates
                      from phase_plan before a contract review is paid
                      for, and again in phase_iterate, instead of
                      reporting all_tickets_done with nothing built
  human-facing output the gate prints the absolute path to Plan.md, and
                      an escalate reason prints in full instead of a
                      54-character window starting mid-word
  retry feedback      attempt 2 carries the verdict that rejected
                      attempt 1 (8.1.5: the dispatch was the ticket body
                      and nothing else, so a retry could only help a
                      nondeterministic fault)
  no-op session       a Generator that changed nothing, twice, escalates
                      instead of buying a third identical session — but
                      a relaunch after a dead trial still may write
                      nothing
  first green         under `final-pass`, the iteration where a criterion
                      FIRST reads green buys an audit (8.1.5: forged
                      evidence sat green for five committed tickets)
  evidence ownership  at most one ticket's Boundary may admit a
                      criterion's source file, and it must name the file
                      rather than its tree
  budget reload       a raised cap is picked up mid-loop; criteria stay
                      frozen
  journal record      the driver writes one on EVERY terminal exit,
                      including an escalation, and never overwrites the
                      user's Feedback block
  close               refuses an unfinished loop, then records, commits
                      and removes the ephemerals — and leaves the merge
                      to the user
  hook                deny/allow matrix per CDD_ROLE, driven by real
                      PreToolUse JSON on stdin — both the Write/Edit
                      branch and (8.1) the Bash write-target scan, plus
                      one test that pins the interpreter-escape gap as
                      knowingly out of scope
  8.1.16              the two 2026-09-02 retros: cd tracked per shell
                      segment, quoted spans as data on the loose net,
                      escaped quotes, listing forms with options; the
                      output gate before PASS; the retry cap
                      adjudicated once; the Monitor's memory and the
                      driver's overrule; `max_gpu_hours: 0`; .env/venv
                      seeded into a worktree; a remembered contract
                      review; `note`; denials counted as records and
                      shown in the journal
  8.1.17              the 2026-09-18 agentRl retro: the driver decides
                      stall from mtimes and overrules the Monitor;
                      contract review capped per loop; an `is_error`
                      result is a dead session and is redispatched; a
                      gate re-announces itself every 4 h; the journal
                      carries ONE record (the Feedback split landed on
                      the header sentence); close refuses a template
                      Feedback block; effort per role (`--effort`),
                      per-role sessions/minutes/spend in status and the
                      journal, and Taipei time on every stamp
"""
import json
import os
import re
import shutil
import contextlib
import importlib.util
import io
import itertools
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
HOOK = HERE.parent / "hooks" / "enforce_authority.py"

import loop  # noqa: E402  (import after sys.path juggling)


def load_hook():
    """Import the hook as a module so its parser can be unit-tested.

    v8.1.3: the hook lives outside any package and is named for its
    executable role, so it cannot be `import`ed. Until now it was only
    ever exercised end-to-end through subprocess, which proved the
    verdicts but never the parsing beneath them -- and the 8.1.3 defect
    lived in the parsing (see TestBoundaryParsing). Loading it here is
    cheaper than moving or duplicating the file; `main()` stays inert
    because the module name is not "__main__".
    """
    spec = importlib.util.spec_from_file_location("cdd_hook", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = load_hook()

# DriverCase stubs require_cli to keep the suite offline; keep a
# handle on the real one so TestAuthGate can exercise it.
REAL_REQUIRE_CLI = loop.require_cli
GPU_UTIL_REAL = loop.gpu_util          # 8.3.2: DriverCase stubs it
REAL_SH = loop.sh


# ---------- harness ----------------------------------------------------

def use_root(tmp: Path) -> None:
    """Rebind the driver's module-level paths onto a throwaway root."""
    loop.ROOT = tmp
    loop.GOAL_MD = tmp / "Goal.md"                      # 8.4.0-preview
    loop.EXPERIMENT = tmp / "Experiment.md"
    loop.STRATEGY = tmp / "strategy.json"
    loop.GSTATE = tmp / "goal-state.json"
    loop.FINDINGS = tmp / "Findings.md"
    loop.STATE = tmp / "loop-state.json"
    loop.LEDGER = tmp / "ledger.jsonl"
    loop.EVENTS = tmp / "events.jsonl"
    loop.VERDICT = tmp / "verdict.json"
    loop.APPROVALS = tmp / "approvals"
    loop.AGENTS = tmp / ".claude" / "agents"
    loop.SETTINGS = tmp / ".claude" / "settings.json"
    loop.NOTIFY = tmp / ".claude" / "driver" / "notify.sh"
    loop.MANIFEST = tmp / ".claude" / "driver" / "manifest.json"


GOAL_LEVEL = ("models", "effort")        # 8.4.0-preview: the human's keys


def md_contract(title: str, cfg: dict, prose: str = "") -> str:
    """A Goal.md / Experiment.md with one `## Contract` json block."""
    return (f"# {title}\n\n{prose}\n## Contract\n```json\n"
            f"{json.dumps(cfg, indent=2)}\n```\n")


DIRECTION = ("## From the direction to this experiment\n"
             "Direction: the test goal. Answers: U1. If the number "
             "reads green it is Known; if not, it is Ruled out.\n\n")


def write_contracts(root: Path, cfg: dict) -> None:
    """Split one old-style goal.json dict into Goal.md (models, effort,
    goal-level budgets) and Experiment.md (everything else)."""
    goal = {"goal": cfg.get("goal", "test goal"),
            "budgets": {"max_usd": 100, "max_experiments": 5},
            "models": dict(loop.DEFAULT_MODELS)}
    exp = {"answers": "U1", "builds_on": []}
    for k, v in cfg.items():
        if k in GOAL_LEVEL:
            goal[k] = v
        else:
            exp[k] = v
    (root / "Goal.md").write_text(md_contract("Goal", goal))
    (root / "Experiment.md").write_text(md_contract("Experiment", exp,
                                                     DIRECTION))


def install_machinery(tmp: Path, wired: bool = True) -> None:
    (tmp / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
    (tmp / ".claude" / "hooks").mkdir(parents=True, exist_ok=True)
    (tmp / ".claude" / "rules").mkdir(parents=True, exist_ok=True)
    for r in loop.ROLES:
        (tmp / ".claude" / "agents" / f"cdd-{r}.md").write_text(f"# {r}")
    # 8.2.2: the real hook, wired to block on failure -- machinery()
    # now runs it once and refuses a wiring that can fail open.
    shutil.copy(HOOK, tmp / ".claude" / "hooks" / "enforce_authority.py")
    (tmp / ".claude" / "rules" / "loop-protocol.md").write_text("#")
    hooks = {"hooks": {"PreToolUse": [{"hooks": [{"command":
             "python3 .claude/hooks/enforce_authority.py",
             "onFailure": "block"}]}]}} \
        if wired else {"hooks": {}}
    (tmp / ".claude" / "settings.json").write_text(json.dumps(hooks))


class FakeClock:
    """Deterministic replacement for the `time` module inside loop.py."""

    def __init__(self, start=1_000_000.0, step=0.0):
        self.t, self.step = start, step

    def time(self):
        return self.t

    def sleep(self, _sec):
        self.t += self.step


# 8.2.6: the Feedback line close refuses blank (USER_WORDS_BLANK).
WORDS = "- User's words (verbatim + date, or \"none given\"):"

class DriverCase(unittest.TestCase):
    @staticmethod
    def _drop_driver_locks():
        while loop._DRIVER_LOCK:
            os.close(loop._DRIVER_LOCK.pop())

    def setUp(self):
        # .resolve() restores the invariant loop.py:44 gives ROOT in
        # production. git reports worktree paths as realpaths, so an
        # unresolved root makes find_loop() compare /var/... against
        # /private/var/... on macOS -- a harness bug that reads as a
        # driver bug. Resolving in find_loop() instead would still need
        # the test to resolve, so it is two changes for none of the gain.
        self.tmp = Path(tempfile.mkdtemp(prefix="cdd-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._real_time = loop.time
        self.addCleanup(lambda: setattr(loop, "time", self._real_time))
        # v8.1.1: stubs used to leak between tests -- a case that
        # replaced loop.claude left it replaced for every case after it,
        # making the suite order-dependent.
        # wait_approval joined the list in v8.1.7: TestObservability
        # stubs it, and unittest runs classes in name order, so every
        # later suite silently inherited a gate that never blocks and
        # never emits -- the same leak this loop was written for.
        for _n in ("claude", "git_commit", "subprocess", "sh",
                   "require_cli", "flush_pregate",
                   "SESSION_RETRY_SECONDS", "NETWORK_PROBE_SECONDS",
                   "MAX_NETWORK_WAIT_MIN", "network_up", "DIE_HEAD",
                   "gpu_util"):
            self.addCleanup(setattr, loop, _n, getattr(loop, _n))
        # v8.1.13: the retry before a re-dispatch is a real 30s pause in
        # production and must be zero here -- set for EVERY case, not
        # only the ones about it, because any stub that returns
        # unparseable output now costs that pause twice.
        loop.SESSION_RETRY_SECONDS = 0
        # 8.3.3: a driver lock taken in a test is released with it.
        self.addCleanup(self._drop_driver_locks)
        # 8.3.2: the suite never reads the host's GPU.
        loop.gpu_util = lambda: None
        # v8.1.19: the suite is offline, so the connectivity wait is
        # zero by default (a stubbed 529 would otherwise probe the real
        # network and sleep for two hours); the B3 cases raise the cap
        # through goal.json and fake the clock.
        loop.NETWORK_PROBE_SECONDS = 0
        loop.MAX_NETWORK_WAIT_MIN = 0
        loop.network_up = lambda: False
        # the suite is offline by contract; TestAuthGate exercises
        # the real probe with a stubbed subprocess.
        loop.require_cli = lambda: None
        use_root(self.tmp)
        install_machinery(self.tmp)
        (self.tmp / "logs").mkdir(exist_ok=True)

    def iterate_state(self, **over):
        """A fresh `iterate`-phase loop state, as the driver has it after
        the plan gate. 8.1.21: this dict was pasted 23 times."""
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started_epoch": loop.time.time()}
        st.update(over)
        return st

    def write_goal(self, **over):
        cfg = {"goal": "test goal", "type": "modify",
               "criteria": [{"metric": "acc", "op": ">", "value": 0.0,
                             "source": "results/out.json",
                             "probe": "smoke: acc 0.31 on 10 samples"}],
               "budgets": {"max_iterations": 8, "max_usd": 10},
               "evaluation_cadence": "per-iteration",
               "monitor": {"interval_min": 1},
               "models": dict(loop.DEFAULT_MODELS)}
        cfg.update(over)
        write_contracts(self.tmp, cfg)
        return cfg

    def results(self, payload, path="results/out.json"):
        p = self.tmp / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(payload if isinstance(payload, str)
                     else json.dumps(payload))

    def events(self):
        if not loop.EVENTS.exists():
            return []
        return [json.loads(l) for l in
                loop.EVENTS.read_text().splitlines() if l.strip()]

    def ledger(self):
        if not loop.LEDGER.exists():
            return []
        return [json.loads(l) for l in
                loop.LEDGER.read_text().splitlines() if l.strip()]


# ---------- gate 4: check_criteria ------------------------------------

class TestCheckCriteria(DriverCase):

    def test_nested_metrics_pass(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.31}})
        ok, res = loop.check_criteria(cfg)
        self.assertTrue(ok)
        self.assertEqual(res[0]["actual"], 0.31)

    def test_flat_metric_pass(self):
        cfg = self.write_goal()
        self.results({"acc": 0.31})
        ok, _ = loop.check_criteria(cfg)
        self.assertTrue(ok)

    def test_threshold_not_met(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.0}})     # the MMMU-zero case
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertEqual(res[0]["why"], "threshold not met")

    def test_missing_source_fails_closed(self):
        cfg = self.write_goal()
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertIn("does not exist", res[0]["why"])

    def test_corrupt_source_fails_closed(self):
        cfg = self.write_goal()
        self.results("{not json")
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertIn("not readable JSON", res[0]["why"])

    def test_absent_metric_fails_closed(self):
        cfg = self.write_goal()
        self.results({"metrics": {"other": 1}})
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertIn("not in", res[0]["why"])

    def test_uncomparable_types_fail_closed(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": "high"}})
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertIn("cannot compare", res[0]["why"])

    def test_no_criteria_is_not_a_pass(self):
        cfg = self.write_goal(criteria=[])
        ok, res = loop.check_criteria(cfg)
        self.assertFalse(ok, "an empty criteria list must not pass")
        self.assertEqual(res, [])

    def test_all_operators(self):
        for op, val, actual, expect in [(">=", 1, 1, True),
                                        (">", 1, 1, False),
                                        ("<=", 1, 1, True),
                                        ("<", 1, 0, True),
                                        ("==", 1, 1, True),
                                        ("!=", 1, 1, False)]:
            cfg = self.write_goal(criteria=[{"metric": "m", "op": op,
                                             "value": val,
                                             "source": "r.json"}])
            self.results({"metrics": {"m": actual}}, "r.json")
            ok, _ = loop.check_criteria(cfg)
            self.assertEqual(ok, expect, f"{actual} {op} {val}")


# ---------- gate 2: validate_goal -------------------------------------

class TestValidateGoal(DriverCase):

    def assertDies(self, cfg, needle):
        with self.assertRaises(SystemExit):
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.validate_goal(cfg)
                finally:
                    sys.stderr = real

    def test_rejects_empty_criteria(self):
        self.assertDies({"criteria": [], "budgets": {"max_usd": 1}},
                        "criteria")

    def test_rejects_missing_criteria(self):
        self.assertDies({"budgets": {"max_usd": 1}}, "criteria")

    def test_rejects_unknown_operator(self):
        self.assertDies({"criteria": [{"metric": "a", "op": "~=",
                                       "value": 1, "source": "s"}],
                         "budgets": {"max_usd": 1}}, "op")

    def test_rejects_missing_budgets(self):
        self.assertDies({"criteria": [{"metric": "a", "op": ">",
                                       "value": 1, "source": "s"}]},
                        "budgets")

    def test_rejects_malformed_preflight(self):
        self.assertDies({"criteria": [{"metric": "a", "op": ">",
                                       "value": 1, "source": "s"}],
                         "budgets": {"max_usd": 1},
                         "preflight": [{"run": "true"}]}, "preflight")

    VALID = {"type": "modify",
             "criteria": [{"metric": "a", "op": ">", "value": 1,
                           "source": "s", "probe": "ran it: a = 3"}],
             "budgets": {"max_usd": 1},
             "preflight": [{"name": "n", "run": "true"}],
             "models": {"planner": "claude-fable-5-1",
                        "generator": "claude-sonnet-5",
                        "evaluator": "claude-opus-5",
                        "strategist": "claude-opus-5-5"}}

    def test_accepts_valid_contract(self):
        loop.validate_goal(self.VALID)

    # v8.1.16: every role names its model by FULL ID, version included.
    def test_rejects_missing_models(self):
        cfg = {k: v for k, v in self.VALID.items() if k != "models"}
        self.assertDies(cfg, "models")

    def test_rejects_a_tier_alias(self):
        for alias in ("opus", "sonnet", "haiku", "claude-opus", "default"):
            cfg = dict(self.VALID, models=dict(self.VALID["models"],
                                               generator=alias))
            self.assertDies(cfg, "models.generator")

    def test_every_role_must_be_named(self):
        models = {r: m for r, m in self.VALID["models"].items()
                  if r != "strategist"}
        self.assertDies(dict(self.VALID, models=models), "models.strategist")


# ---------- gate 3: preflight -----------------------------------------

class TestPreflight(DriverCase):

    def test_all_pass(self):
        loop.preflight({"preflight": [{"name": "yes", "run": "true"}]})
        self.assertEqual([e for e in self.events()
                          if e["event"] == "preflight"][0]["detail"][:2],
                         "ok")

    def test_any_failure_aborts(self):
        with self.assertRaises(SystemExit):
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.preflight({"preflight": [
                        {"name": "ok one", "run": "true"},
                        {"name": "missing env", "run": "test -f .env"}]})
                finally:
                    sys.stderr = real

    def test_none_declared_is_logged_not_silent(self):
        loop.preflight({})
        self.assertTrue(any(e["event"] == "preflight_none"
                            for e in self.events()))

    def test_output_is_not_logged(self):
        """A check that prints a secret must not leak it into events."""
        loop.preflight({"preflight": [
            {"name": "leaky", "run": "echo sk-SECRET-abc123"}]})
        self.assertNotIn("SECRET", loop.EVENTS.read_text())


# ---------- budgets ---------------------------------------------------

class TestBudgets(DriverCase):

    def test_max_usd_enforced(self):
        """v8.0 metered spent_usd but budget_exceeded never read it."""
        cfg = {"budgets": {"max_usd": 5}}
        self.assertEqual(loop.budget_exceeded({"spent_usd": 4.9}, cfg), "")
        self.assertEqual(loop.budget_exceeded({"spent_usd": 5.0}, cfg),
                         "max_usd")

    def test_gpu_hours_enforced(self):
        cfg = {"budgets": {"max_gpu_hours": 2}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 2.1}, cfg),
                         "max_gpu_hours")

    def test_iterations_and_replans(self):
        self.assertEqual(loop.budget_exceeded(
            {"iteration": 8}, {"budgets": {"max_iterations": 8}}),
            "max_iterations")
        self.assertEqual(loop.budget_exceeded(
            {"replans": 4}, {"budgets": {"max_replans": 3}}),
            "max_replans")


class TestSeedGoalFiles(DriverCase):
    """v8.1.9. `start` re-copied the primary tree's goal.json over the
    worktree's on every resume, and the worktree's is the copy the
    running driver reads. A user-approved budget raise (15 -> 18
    iterations) was silently reverted twice in one loop on 2026-08-02,
    and because a restart itself costs an iteration, each repair round
    paid for the failure it was repairing."""

    def dirs(self):
        primary, wt = self.tmp / "primary", self.tmp / "wt"
        primary.mkdir(), wt.mkdir()
        return primary, wt

    def test_seeds_a_fresh_worktree(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("# Goal")
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), "# Goal")

    def test_never_overwrites_the_loops_own_copy(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text('{"max_usd": 15}')
        (wt / "Goal.md").write_text('{"max_usd": 18}')
        (wt / "goal-state.json").write_text("{}")         # a resume
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), '{"max_usd": 18}')
        self.assertIn("WINS", out.getvalue())

    def test_a_fresh_goal_runs_the_users_copy(self):
        """preview.2, T1': a committed Goal.md won over the reviewed one."""
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("reviewed")
        (wt / "Goal.md").write_text("committed, never reviewed")
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), "reviewed")

    def test_identical_copies_say_nothing(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("same")
        (wt / "Goal.md").write_text("same")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.seed_goal_files(primary, wt)
        self.assertEqual(out.getvalue(), "")


# ---------- trials ----------------------------------------------------

class TestRunTrial(DriverCase):

    def test_no_trial_field_is_a_noop(self):
        st = {"iteration": 1}
        self.assertTrue(loop.run_trial("T", "no fields here", st,
                                       self.write_goal()))

    def test_gpu_hours_billed_from_trial_start(self):
        """v8.0 reset t0 on every poll, so only the last interval was
        ever billed and max_gpu_hours could not trip."""
        clock = FakeClock(step=1800.0)          # 30 min per sleep()
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.2\n**Monitor Profile:** none"
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        loop.run_trial("T", body, st, cfg)
        # The fake clock advances well past an hour; billing must reflect
        # elapsed-since-start, not since-last-poll.
        self.assertGreater(st["gpu_hours"], 0.4)

    def test_killed_trial_returns_false(self):
        """v8.0 returned True after a crash-class kill, so the Evaluator
        graded a truncated run."""
        clock = FakeClock(step=600.0)
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 2}
        body = ("**Trial:** echo CUDA out of memory; sleep 30\n"
                "**Monitor Profile:** kill_on: `CUDA out of memory`")
        self.assertFalse(loop.run_trial("T", body, st, cfg))
        self.assertTrue(any(e["event"] == "trial_killed"
                            for e in self.events()))
        self.assertGreater(st["gpu_hours"], 0.0,
                           "a killed trial must still be billed")

class TestWhereTheTimeWent(DriverCase):
    """8.3.2: the GPU's idle share was computed by hand once (opd-pipe:
    trials 68.5 h of 126.4 h runtime) and never measured inside a trial."""

    def test_a_trial_records_its_hours_and_gpu_utilisation(self):
        loop.time = FakeClock(step=30.0)
        samples = itertools.chain([40.0, 80.0], itertools.repeat(60.0))
        loop.gpu_util = lambda: next(samples)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.3\n**GPUs:** 2\n**Monitor Profile:** x"
        self.assertTrue(loop.run_trial("T", body, st, self.write_goal()))
        self.assertGreater(st["trial_hours"], 0)
        self.assertAlmostEqual(st["gpu_hours"], 2 * st["trial_hours"],
                               places=2)
        self.assertGreaterEqual(st["gpu_util"]["n"], 2)
        done = [e for e in self.events() if e["event"] == "trial_done"][0]
        self.assertIsNotNone(done["gpu_util"])
        self.assertIn("GPU util mean", done["detail"])

    def test_no_gpu_means_no_samples_and_no_error(self):
        loop.time = FakeClock(step=30.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        st = {"iteration": 1}
        loop.run_trial("T", "**Trial:** sleep 0.2\n**Monitor Profile:** x",
                       st, self.write_goal())
        self.assertNotIn("gpu_util", st)
        done = [e for e in self.events() if e["event"] == "trial_done"][0]
        self.assertIsNone(done["gpu_util"])

    def test_gpu_util_reads_nvidia_smi_and_skips_na(self):
        real = GPU_UTIL_REAL
        with mock.patch.object(loop.shutil, "which", lambda _: "/x"), \
                mock.patch.object(loop.subprocess, "run", lambda *a, **k:
                                  types.SimpleNamespace(
                                      stdout="30\n[N/A]\n50\n")):
            self.assertEqual(real(), 40.0)
        with mock.patch.object(loop.shutil, "which", lambda _: None):
            self.assertIsNone(real())

    def test_the_journal_splits_runtime_and_calendar(self):
        st = {"trial_hours": 6.0, "gate_hours": 2.0,
              "gpu_util": {"sum": 140.0, "n": 2},
              "roles": {"evaluator": {"minutes": 180},
                        "generator": {"minutes": 60},
                        "monitor": {"minutes": 30}}}
        lines = loop.time_lines(st, 10.0, 15.0)
        self.assertIn("trials held the GPU 6.0h (60 % of runtime)", lines[0])
        self.assertIn("evaluator 3.0h", lines[0])
        self.assertNotIn("monitor", lines[0])       # it runs in the trial
        self.assertNotIn(" · driver", lines[0])     # 10 - 6 - 4 = 0
        self.assertEqual(lines[1], "- not running: gates 2.0h · "
                                   "driver down 3.0h")
        self.assertIn("mean 70 %", lines[2])


# ---------- contract review (fail-closed) -----------------------------

class TestContractReview(DriverCase):

    def test_missing_verdict_is_revise_not_ok(self):
        """v8.0: load(VERDICT, {}).get("verdict", "OK") — a crashed
        Evaluator silently passed the safety pre-gate."""
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            return ""                      # never writes verdict.json
        loop.claude = fake
        st = {}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), st)
        # v8.1.4: reviews = revisions + 1, so an always-unreadable
        # verdict is three fail-closed reviews, not two. v8.1.19 (B10):
        # each LIVE session that wrote no verdict is asked once more, so
        # every review costs two dispatches here.
        self.assertEqual(calls.count("evaluator"),
                         2 * (loop.MAX_REVISIONS + 1))
        self.assertTrue(any(e["event"] == "contract_review_unreadable"
                            for e in self.events()))

    def test_corrupt_verdict_is_revise(self):
        def fake(_st, role, prompt, *a, **k):
            loop.VERDICT.write_text("{broken")
            return ""
        loop.claude = fake
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})

    def test_ok_verdict_advances_to_gate(self):
        def fake(_st, role, prompt, *a, **k):
            loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return ""
        loop.claude = fake
        st = {}
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(st["phase"], "gate")

    # ---- v8.1.4: every revision gets reviewed ------------------------

    def test_the_last_revision_is_reviewed_not_discarded(self):
        """2026-07-30 toy run 3: the driver bought a Planner revision
        after its final review, escalated without looking at it, and the
        discarded revision had fixed the very defect the review flagged.
        The escalation named a plan that was no longer on disk."""
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            # REVISE, REVISE, then the second revision is good.
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "OK" if calls.count("evaluator") == 3
                 else "REVISE"}))
            return ""
        loop.claude = fake
        st = {}
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(st["phase"], "gate")
        self.assertEqual(calls, ["evaluator", "planner",
                                 "evaluator", "planner", "evaluator"])

    def test_no_revision_is_bought_that_nothing_will_review(self):
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            loop.VERDICT.write_text(json.dumps({"verdict": "REVISE"}))
            return ""
        loop.claude = fake
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})
        self.assertEqual(calls[-1], "evaluator",
                         "the last thing paid for must be a review, so "
                         "Evaluation.md describes the plan on disk")
        self.assertEqual(calls.count("planner"), loop.MAX_REVISIONS)
        self.assertEqual(calls.count("evaluator"), loop.MAX_REVISIONS + 1)


# ---------- gate 1: machinery -----------------------------------------

class TestMachinery(DriverCase):

    def assertDies(self):
        return self.assertRaises(SystemExit)

    def test_missing_agent_aborts(self):
        (self.tmp / ".claude" / "agents" / "cdd-strategist.md").unlink()
        with self.assertDies():
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.machinery()
                finally:
                    sys.stderr = real

    def test_unwired_hook_aborts(self):
        install_machinery(self.tmp, wired=False)
        with self.assertDies():
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.machinery()
                finally:
                    sys.stderr = real

    def test_complete_install_passes(self):
        loop.machinery()
        self.assertTrue(any(e["event"] == "machinery_ok"
                            for e in self.events()))


# ---------- the state machine, with a stubbed Claude -----------------

PLAN = """# Plan

### Phase 1, Step 1: First ticket
**Boundary:** src/

### Phase 1, Step 2: Second ticket
**Boundary:** src/other/
"""


class TestStateMachine(DriverCase):

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"

    def test_pass_path_marks_and_commits_each_ticket(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok",
                     "evidence": ["pytest: 3 passed"]}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        self.assertEqual(st["phase"], "final_eval")
        self.assertEqual((self.tmp / "Plan.md").read_text().count("[x]"), 2)
        self.assertEqual(len([e for e in self.events()
                              if e["event"] == "ticket_done"]), 2)

    def test_criteria_regression_forces_retry_without_a_model(self):
        """A criterion that was green going red is a RETRY on the
        deterministic evidence alone — no Evaluator opinion involved."""
        cfg = self.write_goal(evaluation_cadence="final-pass")
        self.results({"metrics": {"acc": 0.5}})
        state = {"n": 0}

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                state["n"] += 1
                if state["n"] == 1:
                    self.results({"metrics": {"acc": 0.0}})   # breaks it
                else:
                    self.results({"metrics": {"acc": 0.5}})   # fixes it
            return "done"
        loop.claude = fake
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0,
              # v8.1.12: keyed `metric@source`, not the bare name
              "criteria_green": ["acc@results/out.json"],
              "started_epoch": loop.time.time()}
        loop.phase_iterate(cfg, st)
        self.assertTrue(any(e["event"] == "regression"
                            for e in self.events()))
        self.assertTrue(any(r["verdict"] == "RETRY"
                            for r in self.ledger()))

    def test_final_pass_cadence_is_no_longer_unchecked(self):
        """v8.0 auto-PASSed with zero checks under final-pass. Now the
        deterministic gate still runs and a failing criterion blocks."""
        cfg = self.write_goal(evaluation_cadence="final-pass")
        self.results({"metrics": {"acc": 0.0}})   # never satisfied
        loop.claude = lambda *a, **k: "done"
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        ledger = self.ledger()
        self.assertTrue(ledger, "the ledger must record the attempt")
        self.assertTrue(all("criteria" in r for r in ledger),
                        "every ledger row carries a criteria snapshot")

    def test_budget_stops_before_next_ticket(self):
        cfg = self.write_goal(budgets={"max_iterations": 1, "max_usd": 10})
        self.results({"metrics": {"acc": 0.5}})
        loop.claude = lambda *a, **k: "done"
        st = {"phase": "iterate", "iteration": 1, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started_epoch": loop.time.time()}
        loop.phase_iterate(cfg, st)
        self.assertTrue(any("budget exhausted" in str(e.get("detail"))
                            for e in self.events()))

    def test_generator_stop_escalates(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        loop.claude = lambda _st, role, *a, **k: (
            "STATUS: stopped — needs an architectural decision"
            if role == "generator" else "")
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        self.assertTrue(any(e["event"] == "escalate"
                            for e in self.events()))
        self.assertNotIn("[x]", (self.tmp / "Plan.md").read_text())

    def test_final_gate_blocks_before_paying_the_evaluator(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.0}})
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role)
                                                 or "")
        st = {}
        loop.phase_final(cfg, st)
        self.assertEqual(calls, [], "no Evaluator call on a failed gate")
        self.assertNotEqual(st.get("phase"), "done")

    def test_final_gate_then_provenance_audit(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        prompts = []

        def fake(_st, role, prompt, *a, **k):
            prompts.append(prompt)
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "PASS", "reason": "provenance corroborated"}))
            return ""
        loop.claude = fake
        st = {}
        loop.phase_final(cfg, st)
        self.assertEqual(st["phase"], "done")
        self.assertIn("PROVENANCE", prompts[0])


# ---------- the PreToolUse hook, driven by real JSON ------------------

class HookCaller:
    """Shared plumbing. Not a TestCase, so nothing here is collected
    twice by the subclasses below."""

    ALLOW, DENY = 0, 2
    LOGGED = "logged"    # 8.4.0-preview S3: allowed, recorded, not denied

    def call(self, role, tool, tool_input, boundary=""):
        env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": boundary,
               "CLAUDE_PROJECT_DIR": "/repo"}
        r = subprocess.run([sys.executable, str(HOOK)], env=env, text=True,
                           input=json.dumps({"tool_name": tool,
                                             "tool_input": tool_input}),
                           capture_output=True)
        if r.returncode == 0 and "CDD authority: LOGGED" in r.stderr:
            return self.LOGGED
        return r.returncode


class TestHook(HookCaller, unittest.TestCase):
    """Offline coverage of the authority hook: exhaustive rather than
    end-to-end, and it needs no `claude` login. The manual walkthrough it
    replaces lived in a draft INSTALL.md that never shipped."""

    def test_interactive_session_unrestricted(self):
        self.assertEqual(self.call("", "Write",
                                   {"file_path": "/repo/Concept.md"}),
                         self.ALLOW)

    def test_git_writes_denied_for_every_role(self):
        for role in ("strategist", "planner", "generator", "evaluator"):
            for cmd in ("git commit -m x", "git add -A", "git push",
                        "git worktree add ../x", "git reset --hard"):
                self.assertEqual(self.call(role, "Bash", {"command": cmd}),
                                 self.DENY, f"{role}: {cmd}")

    def test_read_only_git_allowed(self):
        for cmd in ("git status", "git log --oneline", "git diff HEAD"):
            self.assertEqual(self.call("generator", "Bash",
                                       {"command": cmd}), self.ALLOW, cmd)

    def test_goal_files_protected_from_all_roles(self):
        for role in ("planner", "generator", "evaluator"):
            for f in ("goal.json", "Goal.md", "ledger.jsonl",
                      "loop-state.json", "events.jsonl"):
                self.assertEqual(self.call(role, "Write",
                                           {"file_path": f"/repo/{f}"}),
                                 self.DENY, f"{role}: {f}")

    def test_generator_denied_core_files(self):
        for f in ("Concept.md", "Architecture.md", "README.md", "Plan.md",
                  "CLAUDE.md", "skills/mode-loop/SKILL.md",
                  "docs/api.md"):
            self.assertEqual(self.call("generator", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_generator_boundary(self):
        self.assertEqual(self.call("generator", "Write",
                                   {"file_path": "/repo/src/foo/a.py"},
                                   boundary="src/foo/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Write",
                                   {"file_path": "/repo/src/bar/a.py"},
                                   boundary="src/foo/"), self.DENY)

    def test_evaluator_writes_only_its_two_files(self):
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/Evaluation.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/verdict.json"}),
                         self.ALLOW)
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/src/a.py"}),
                         self.DENY)

    def test_monitor_writes_nothing(self):
        self.assertEqual(self.call("monitor", "Write",
                                   {"file_path": "/repo/logs/x.log"}),
                         self.DENY)

    def test_planner_denied_src_and_docs(self):
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/src/a.py"}),
                         self.DENY)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/docs/api.md"}),
                         self.DENY)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/docs/DEVIATIONS.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/Architecture.md"}),
                         self.ALLOW)


class TestHookBashWrites(HookCaller, unittest.TestCase):
    """The Bash branch (v8.1). Before this, core files and ticket
    Boundaries were unguarded on the shell path: `echo x >
    Architecture.md` was allowed for every role, so the authority matrix
    was enforcement for Write and prose for Bash."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- core files ---------------------------------------------------

    def test_redirect_to_core_file_denied(self):
        for cmd in ("echo hi > Architecture.md",
                    "echo hi >> Concept.md",
                    "cat x > README.md",
                    "echo x > Plan.md",
                    "echo x > CLAUDE.md",
                    "echo x > skills/mode-loop/SKILL.md"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)

    def test_sed_inplace_on_core_denied(self):
        self.assertEqual(self.bash("generator",
                                   "sed -i 's/a/b/' Plan.md"), self.DENY)
        self.assertEqual(self.bash("generator",
                                   "sed -i.bak 's/a/b/' Architecture.md"),
                         self.DENY)

    def test_cp_mv_rm_dd_to_core_denied(self):
        for cmd in ("cp template.md README.md",
                    "mv notes.md Concept.md",
                    "rm Concept.md",
                    "rm -f Architecture.md",
                    "dd if=/dev/zero of=Architecture.md",
                    "truncate -s 0 Plan.md",
                    "tee Architecture.md < x"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)

    def test_reading_core_files_still_allowed(self):
        for cmd in ("cat Architecture.md",
                    "grep -n foo Concept.md",
                    "head -20 Plan.md",
                    "git log --oneline",
                    "git diff HEAD -- Architecture.md"):
            self.assertEqual(self.bash("generator", cmd), self.ALLOW, cmd)

    # ---- ticket boundary ---------------------------------------------

    def test_shell_write_inside_boundary_allowed(self):
        self.assertEqual(self.bash("generator", "echo x > src/foo/a.py",
                                   boundary="src/foo/"), self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "mv src/foo/a.py src/foo/b.py",
                                   boundary="src/foo/"), self.ALLOW)

    def test_shell_write_outside_boundary_is_logged(self):
        # 8.4.0-preview S3: was DENY; the parse is unchanged.
        self.assertEqual(self.bash("generator", "echo x > src/bar/a.py",
                                   boundary="src/foo/"), self.LOGGED)
        self.assertEqual(self.bash("generator",
                                   "sed -i 's/a/b/' src/bar/a.py",
                                   boundary="src/foo/"), self.LOGGED)

    # ---- logs/ must stay writable for every role --------------------

    def test_run_command_tee_to_logs_allowed(self):
        """Every ticket's Run Command tees to logs/latest.log, and the
        Evaluator is REQUIRED to execute it. Blocking logs/ would make
        the Evaluator unable to do its job."""
        cmd = "pytest tests/ -v 2>&1 | tee logs/latest.log"
        for role in ("generator", "evaluator", "planner"):
            self.assertEqual(self.bash(role, cmd, boundary="src/foo/"),
                             self.ALLOW, role)

    def test_monitor_still_writes_nothing(self):
        self.assertEqual(self.bash("monitor", "echo x > logs/a.log"),
                         self.DENY)
        self.assertEqual(self.bash("monitor", "echo x > anything.txt"),
                         self.DENY)

    # ---- role parity with the Write branch --------------------------

    def test_evaluator_shell_write_is_logged(self):
        self.assertEqual(self.bash("evaluator", "echo hello > notes.txt"),
                         self.LOGGED)
        self.assertEqual(self.bash("evaluator", "echo x > Evaluation.md"),
                         self.ALLOW)

    def test_planner_shell_write_to_src_is_logged(self):
        self.assertEqual(self.bash("planner", "echo x > src/a.py"),
                         self.LOGGED)
        self.assertEqual(self.bash("planner", "echo x > docs/api.md"),
                         self.DENY)
        self.assertEqual(self.bash("planner",
                                   "echo x >> docs/DEVIATIONS.md"),
                         self.ALLOW)

    def test_goal_files_denied_on_shell_path(self):
        for role in ("planner", "generator", "evaluator"):
            for cmd in ("echo x > goal.json", "sed -i s/a/b/ Goal.md",
                        "rm ledger.jsonl", "echo x >> events.jsonl"):
                self.assertEqual(self.bash(role, cmd), self.DENY,
                                 f"{role}: {cmd}")

    # ---- outside the repo is the VM's problem ------------------------

    def test_writes_outside_repo_allowed(self):
        """The Evaluator is told to reconstruct prior states in /tmp."""
        for cmd in ("echo x > /tmp/scratch.json",
                    "cat foo > /dev/null",
                    "mkdir -p /tmp/cdd && echo y > /tmp/cdd/a"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_interactive_session_unaffected(self):
        self.assertEqual(self.bash("", "echo x > Architecture.md"),
                         self.ALLOW)

    # ---- v8.1.9: reading a protected file is not writing it ----------

    def test_reading_a_goal_file_with_stderr_redirect_allowed(self):
        """The loose net matched `>` ANYWHERE in a command that merely
        NAMED a protected file, so the `>` of `2>&1` read as a write to
        goal.json. On 2026-08-02 that killed a read-only Evaluator audit
        mid-loop; the loop paid for a whole extra session to re-run it
        (journal/from-aibench-retro-20260802.md)."""
        for cmd in ("cat goal.json 2>&1",
                    "python3 -c 'import json' 2>&1 | head",
                    "jq . goal.json 2>&1 | tail -5",
                    "grep -c x ledger.jsonl 2>&1"):
            for role in ("planner", "generator", "evaluator"):
                self.assertEqual(self.bash(role, cmd), self.ALLOW,
                                 f"{role}: {cmd}")

    def test_naming_a_goal_file_while_teeing_elsewhere_allowed(self):
        """Co-occurrence is not a target. A perfectly legal Run Command
        that passes the goal as an argument and tees to logs/ was denied
        for every role, because `goal.json` and `tee` both appeared
        somewhere in the string. The test is per shell segment now."""
        cmd = ("python3 scripts/run.py --goal goal.json 2>&1 "
               "| tee logs/latest.log")
        for role in ("generator", "evaluator", "planner"):
            self.assertEqual(self.bash(role, cmd, boundary="src/foo/"),
                             self.ALLOW, role)

    def test_narrowing_did_not_open_the_write_paths(self):
        """The reason the above is safe: the precise scan denies by
        TARGET, and it is strictly better at it than co-occurrence was."""
        for cmd in ("echo x > goal.json", "echo x >> goal.json",
                    "tee goal.json < a", "cp a goal.json",
                    "mv a Goal.md", "rm -f loop-state.json",
                    "sed -i s/a/b/ ledger.jsonl",
                    "echo x > Findings.md", "echo x > journal/a.md",
                    "echo x > Experiment.md"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)
        # brace expansion writes goal.json.bak, not goal.json: logged
        self.assertEqual(self.bash("generator", "cp goal.json{,.bak}"),
                         self.LOGGED)

    def test_denial_is_logged_where_the_driver_can_see_it(self):
        """v8.1.9: a denial used to exist only on the agent's stderr, so
        a false positive cost a transcript dig to find. One line per
        denial in logs/denials.log; the driver turns the count into an
        event."""
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "", "CLAUDE_PROJECT_DIR": d}
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                input=json.dumps({"tool_name": "Bash",
                                  "tool_input":
                                  {"command": "echo x > Architecture.md"}}),
                capture_output=True)
            self.assertEqual(r.returncode, self.DENY)
            logged = (Path(d) / "logs" / "denials.log").read_text()
            self.assertIn("generator", logged)
            self.assertIn("architecture.md", logged.lower())
            self.assertIn("echo x > Architecture.md", logged)

    # ---- documented gap: this MUST stay allowed knowingly -----------

    def test_interpreter_escape_is_a_known_gap(self):
        """Pinned deliberately. A shell is Turing-complete and a pattern
        matcher is not; adversarial containment is the VM + worktree, not
        this hook (see the hook's module docstring). If someone makes
        this DENY, they have started writing a shell parser — read the
        docstring before changing this test."""
        self.assertEqual(
            self.bash("generator",
                      "python3 -c \"open('Architecture.md','w').write('x')\""),
            self.ALLOW)


# ---------- v8.1.3: a markdown Boundary must match real paths ---------

class TestBoundaryParsing(unittest.TestCase):
    """The 2026-07-30 toy loop escalated on its first ticket: every
    Write the Generator attempted was denied as a Boundary breach,
    including the files its own ticket named.

    The Planner writes the field as markdown -- ``**Boundary:**
    `src/wordfreq/counter.py`, ...`` -- and loop.py passes it through
    verbatim as CDD_BOUNDARY, so every entry arrived backticked and none
    of the comparisons in in_boundary() could ever match. A non-empty
    Boundary that matches nothing is a silent global write ban that
    reports itself as a breach. 112 green tests missed it because no
    case ever fed a Boundary that looked like what a Planner writes.
    """

    def parse(self, value: str) -> list:
        prev = os.environ.get("CDD_BOUNDARY", "")
        os.environ["CDD_BOUNDARY"] = value
        self.addCleanup(os.environ.__setitem__, "CDD_BOUNDARY", prev)
        return hook.boundary_env()

    def test_backticked_entries_parse_to_bare_paths(self):
        self.assertEqual(
            self.parse("`src/wordfreq/counter.py`, `tests/test_cli.py`"),
            ["src/wordfreq/counter.py", "tests/test_cli.py"])

    def test_quoted_entries_parse_to_bare_paths(self):
        self.assertEqual(self.parse("\"src/a.py\", 'tests/b.py'"),
                         ["src/a.py", "tests/b.py"])

    def test_padding_inside_and_outside_the_markup(self):
        self.assertEqual(self.parse("  ` src/a.py ` ,\n`tests/`  "),
                         ["src/a.py", "tests/"])

    def test_plain_entries_are_unchanged(self):
        self.assertEqual(self.parse("src/a.py, tests/"),
                         ["src/a.py", "tests/"])

    def test_a_backticked_boundary_admits_its_own_files(self):
        b = self.parse("`src/wordfreq/counter.py`, `tests/test_cli.py`")
        for f in ("src/wordfreq/counter.py", "tests/test_cli.py"):
            self.assertIsNone(hook.check_write("generator", f, b), f)

    def test_tolerance_is_not_a_pass_all(self):
        """The failure mode of a sloppy fix: strip the markup so widely
        that the Boundary stops constraining anything."""
        b = self.parse("`src/wordfreq/counter.py`")
        self.assertIsNotNone(
            hook.check_write("generator", "src/other/thing.py", b))
        self.assertIsNotNone(hook.check_write("generator", "src", b))

    def test_core_files_stay_denied_inside_a_wide_boundary(self):
        b = self.parse("`src/`, `Architecture.md`")
        self.assertIsNotNone(
            hook.check_write("generator", "architecture.md", b))
        self.assertIsNone(hook.check_write("generator", "src/a.py", b))


class TestHookMarkdownBoundaryEndToEnd(HookCaller, unittest.TestCase):
    """The same three verdicts through the real process, on the exact
    call that escalated the toy loop."""

    MD = "`src/wordfreq/counter.py`, `tests/test_cli.py`"

    def test_the_escalating_write_is_allowed(self):
        self.assertEqual(
            self.call("generator", "Write",
                      {"file_path": "src/wordfreq/counter.py"},
                      boundary=self.MD), self.ALLOW)

    def test_a_breach_is_still_denied(self):
        self.assertEqual(
            self.call("generator", "Write",
                      {"file_path": "src/other/thing.py"},
                      boundary=self.MD), self.DENY)

    def test_shell_writes_share_the_parse(self):
        """bash_write_targets() and Write/Edit both route through
        check_write, so the fix must reach the shell path too."""
        self.assertEqual(
            self.call("generator", "Bash",
                      {"command": "echo x > src/wordfreq/counter.py"},
                      boundary=self.MD), self.ALLOW)
        self.assertEqual(
            self.call("generator", "Bash",
                      {"command": "echo x > src/other/thing.py"},
                      boundary=self.MD), self.LOGGED)


# ---------- v8.1.1: fixes traced to the 2026-07-30 retro ---------------

class TestTrialExitCode(DriverCase):
    """8.1 rewrote run_trial to stop grading incomplete trials, but only
    covered the exits the DRIVER causes (budget kill, Monitor kill). A
    trial that died on its own was still reported as completed, so a
    stale artifact on disk could be graded as its output."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_nonzero_exit_is_not_a_completed_trial(self):
        st = {"iteration": 1}
        body = "**Trial:** exit 7\n**Monitor Profile:** none"
        self.assertFalse(loop.run_trial("T", body, st, self.write_goal()))
        ev = [e for e in self.events() if e["event"] == "trial_failed"]
        self.assertEqual(len(ev), 1)
        self.assertIn("exited 7", ev[0]["detail"])

    def test_zero_exit_still_completes(self):
        st = {"iteration": 2}
        body = "**Trial:** true\n**Monitor Profile:** none"
        self.assertTrue(loop.run_trial("T", body, st, self.write_goal()))
        self.assertFalse(any(e["event"] == "trial_failed"
                             for e in self.events()))

    def test_crash_faster_than_one_poll_is_still_caught(self):
        """The loop-1 regression: the trial died at 1m42s against a
        5-minute poll interval, so no Monitor session ever ran and the
        exit code was the only thing left that could notice."""
        calls = []
        loop.claude = lambda *a, **k: (calls.append(1)
                                       or '{"status": "HEALTHY"}')
        cfg = self.write_goal(monitor={"interval_min": 999})
        body = "**Trial:** exit 1\n**Monitor Profile:** none"
        self.assertFalse(loop.run_trial("T", body, {"iteration": 3}, cfg))
        self.assertEqual(calls, [], "no Monitor ran on this path")


class TestTrialCommandQuoting(DriverCase):
    """v8.1.3, same seam as TestBoundaryParsing, worse consequence.

    A Planner with the markdown habit writes ``**Trial:** `python3
    train.py` ``. run_trial hands that to Popen(shell=True), where
    backticks are command substitution: the inner command runs, then its
    stdout is executed as a command. It never fired in the toy run only
    because build tickets have no Trial field."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_backticked_trial_reaches_popen_bare(self):
        seen = []
        real = loop.subprocess

        class FakeProc:
            returncode = 0

            def poll(self):
                return 0

        loop.subprocess = types.SimpleNamespace(
            Popen=lambda cmd, **kw: (seen.append(cmd) or FakeProc()),
            STDOUT=real.STDOUT)
        body = ("**Trial:** `python3 train.py --lr 0.1`\n"
                "**Monitor Profile:** none")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.write_goal()))
        self.assertEqual(seen, ["python3 train.py --lr 0.1"])

    def test_the_inner_command_output_is_not_executed(self):
        """The consequence, through a real shell. Unstripped, the
        substitution runs `echo` and the outer shell then executes what
        it printed, creating the file. Stripped, the trial merely prints
        it."""
        body = ("**Trial:** `echo touch pwned`\n"
                "**Monitor Profile:** none")
        loop.run_trial("T", body, {"iteration": 2}, self.write_goal())
        self.assertFalse((self.tmp / "pwned").exists(),
                         "the Trial field was evaluated as a command, "
                         "not run as one")


class TestSpendAccounting(DriverCase):
    """8.1 enforced max_usd against a number that never accumulated:
    claude() mutated a privately-loaded copy of the state and the next
    phase-level save(STATE, st) wiped it."""

    def stub_session(self, cost):
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": cost,
                                   "result": "ok"})),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))

    def test_spend_survives_the_phase_boundary(self):
        self.stub_session(10.0)
        cfg = self.write_goal(budgets={"max_usd": 25,
                                       "max_iterations": 99})
        st = {"spent_usd": 0.0, "iteration": 0, "replans": 0,
              "started_epoch": loop.time.time()}
        for _ in range(2):
            loop.claude(st, "planner", "p")
            loop.save(loop.STATE, st)       # what every phase does
        self.assertEqual(st["spent_usd"], 20.0)
        self.assertEqual(loop.load(loop.STATE, {})["spent_usd"], 20.0)
        self.assertEqual(loop.budget_exceeded(st, cfg), "")
        loop.claude(st, "planner", "p")
        self.assertEqual(loop.budget_exceeded(st, cfg), "max_usd")

    def test_unparseable_session_output_costs_nothing(self):
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(stdout="not json"),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        self.write_goal()
        st = {"spent_usd": 1.0}
        self.assertEqual(loop.claude(st, "planner", "p"), "not json")
        self.assertEqual(st["spent_usd"], 1.0)


class TestFieldParsing(DriverCase):
    """8.1's `(.+)$` under re.M took the first physical line and dropped
    the rest, so a multi-line Monitor Profile shipped disarmed."""

    BODY = ("### Phase 1, Step 6: Run harness\n\n"
            "**Input:** configs/eval.yaml\n"
            "**Monitor Profile:** poll every 5 min\n"
            "- cuda_oom: \"CUDA out of memory\"\n"
            "- stall: no new line for 10 min\n"
            "**Boundary:** src/eval/\n"
            "**Run Command:** uv run pytest 2>&1 | tee logs/latest.log\n")

    def test_multiline_field_is_kept_whole(self):
        mp = loop.field(self.BODY, "Monitor Profile")
        self.assertIn("cuda_oom", mp)
        self.assertIn("stall", mp)

    def test_multiline_field_stops_at_the_next_field(self):
        self.assertNotIn("Boundary",
                         loop.field(self.BODY, "Monitor Profile"))

    def test_single_line_fields_unchanged(self):
        self.assertEqual(loop.field(self.BODY, "Input"),
                         "configs/eval.yaml")
        self.assertEqual(loop.field(self.BODY, "Run Command"),
                         "uv run pytest 2>&1 | tee logs/latest.log")

    def test_absent_field_is_empty(self):
        self.assertEqual(loop.field(self.BODY, "Trial"), "")

    def test_field_does_not_bleed_into_the_next_ticket(self):
        two = self.BODY + "\n### Phase 1, Step 7: Next\n\n**Input:** y\n"
        self.assertEqual(loop.field(two, "Run Command"),
                         "uv run pytest 2>&1 | tee logs/latest.log")


class TestHookPlannerNestedClaudeMd(HookCaller, unittest.TestCase):
    """phase-authority.md grants the Planner Read/Write/CREATE on nested
    CLAUDE.md, but the blanket src//tests/ denial made it unreachable --
    the hook contradicting the matrix it exists to enforce."""

    def test_planner_may_create_nested_claude_md(self):
        for f in ("src/eval/adapters/CLAUDE.md", "tests/unit/CLAUDE.md"):
            self.assertEqual(self.call("planner", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.ALLOW, f)

    def test_planner_still_denied_real_code(self):
        for f in ("src/eval/adapters/api.py", "tests/unit/test_api.py",
                  "src/notclaude.md"):
            self.assertEqual(self.call("planner", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_exemption_is_planner_only(self):
        for role in ("generator", "evaluator", "monitor"):
            self.assertEqual(self.call(role, "Write",
                                       {"file_path":
                                        "/repo/src/eval/CLAUDE.md"},
                                       boundary="src/"),
                             self.DENY, role)

    def test_exemption_holds_on_the_bash_path_too(self):
        self.assertEqual(
            self.call("planner", "Bash",
                      {"command": "echo x > src/eval/CLAUDE.md"}),
            self.ALLOW)
        self.assertEqual(
            self.call("planner", "Bash",
                      {"command": "echo x > src/eval/api.py"}),
            self.LOGGED)


class TestTicketMarking(DriverCase):
    """v8.1: the driver's own `[x]` marker made a finished heading
    unmatchable, so the ticket vanished from tickets() instead of being
    reported done. phase_iterate still terminated -- but only because
    "unparseable" and "done" happened to coincide."""

    def test_marked_ticket_is_parsed_and_flagged_done(self):
        marked = PLAN.replace("### Phase 1, Step 1:",
                              "### Phase 1, Step 1 [x]:")
        got = list(loop.tickets(marked))
        self.assertEqual(len(got), 2)
        self.assertEqual([d for _, _, _, d in got], [True, False])
        self.assertEqual(got[0][0], "Phase 1, Step 1")
        self.assertNotIn("[x]", got[0][1], "the title keeps the marker")

    def test_a_finished_plan_still_lists_every_ticket(self):
        done = PLAN
        for tid in ("Phase 1, Step 1", "Phase 1, Step 2"):
            done = done.replace(f"### {tid}:", f"### {tid} [x]:")
        got = list(loop.tickets(done))
        self.assertEqual(len(got), 2, "a completed plan must still parse")
        self.assertTrue(all(d for _, _, _, d in got))

    def test_round_trips_through_the_driver_s_own_rewrite(self):
        rewritten = PLAN.replace("### Phase 1, Step 1:",
                                 "### Phase 1, Step 1 [x]:", 1)
        todo = [i for i, _, _, d in loop.tickets(rewritten) if not d]
        self.assertEqual(todo, ["Phase 1, Step 2"])

    def test_body_style_marker_still_honoured(self):
        body_marked = PLAN.replace("### Phase 1, Step 1: First ticket",
                                   "### Phase 1, Step 1: First ticket\n"
                                   "- [x] done by hand")
        got = list(loop.tickets(body_marked))
        self.assertEqual([d for _, _, _, d in got], [True, False])

    def test_a_planner_s_not_done_marker_parses_and_is_not_done(self):
        """v8.1.18 (B1): `### Phase 1, Step 1 [ ]: Title` produced zero
        tickets and an escalation in three deployments."""
        todo = PLAN.replace("### Phase 1, Step 1:", "### Phase 1, Step 1 [ ]:")
        todo = todo.replace("### Phase 1, Step 2:", "### Phase 1, Step 2 [ ]:")
        got = list(loop.tickets(todo))
        self.assertEqual(len(got), 2)
        self.assertEqual([d for _, _, _, d in got], [False, False])
        self.assertEqual(got[0][1], "First ticket")

    def test_marking_done_replaces_the_planner_s_marker(self):
        todo = PLAN.replace("### Phase 1, Step 1:", "### Phase 1, Step 1 [ ]:")
        marked = loop.mark_done(todo, "Phase 1, Step 1")
        self.assertIn("### Phase 1, Step 1 [x]: First ticket", marked)
        self.assertNotIn("[ ]", marked.split("Step 2")[0])
        self.assertEqual([d for _, _, _, d in loop.tickets(marked)],
                         [True, False])
        # and a heading with no marker still gets one
        self.assertIn("### Phase 1, Step 2 [x]:",
                      loop.mark_done(PLAN, "Phase 1, Step 2"))


# ---------- v8.1.4: the second toy run -------------------------------

PLAN_H2 = PLAN.replace("### ", "## ")     # what the Planner actually wrote


class TestPlanHeadingLevels(DriverCase):
    """The 2026-07-30 re-test: the Planner wrote its tickets as
    `## Phase 1, Step 1: ...` and TICKET was pinned to exactly `### `, so
    the driver parsed ZERO tickets out of a 179-line three-ticket plan --
    and then read "no tickets" as "all tickets done" (TestUnparseablePlan
    below). Same class as the 8.1.3 Boundary defect: a model writes
    markdown in a shape the parser will not accept."""

    def setUp(self):
        super().setUp()
        loop.git_commit = lambda msg: "deadbee"

    def test_h2_and_h4_headings_parse(self):
        for text in (PLAN_H2, PLAN.replace("### ", "#### ")):
            self.assertEqual([i for i, _, _, _ in loop.tickets(text)],
                             ["Phase 1, Step 1", "Phase 1, Step 2"])

    def test_a_heading_that_is_not_a_ticket_stays_ignored(self):
        self.assertEqual(
            list(loop.tickets("# Plan\n\n## Planner Self-Check\ntext\n")),
            [])

    def test_the_marker_preserves_the_heading_level(self):
        """The trap in a naive tolerance fix: the driver marked a done
        ticket with a hardcoded `### `, so a parsed `##` ticket could
        never be marked, and phase_iterate would re-run it until the
        iteration cap."""
        (self.tmp / "Plan.md").write_text(PLAN_H2)
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        text = (self.tmp / "Plan.md").read_text()
        self.assertIn("## Phase 1, Step 1 [x]:", text)
        self.assertNotIn("### ", text, "the level must not be rewritten")
        self.assertEqual(st["phase"], "final_eval")
        self.assertTrue(all(d for _, _, _, d in loop.tickets(text)))

    def test_a_field_stops_at_the_next_heading_of_any_level(self):
        """field()'s lookahead knew only `###`, so the last field of the
        last ticket swallowed whatever prose followed the plan. On a
        **Trial:** field that is a command handed to Popen(shell=True)."""
        body = ("## Phase 1, Step 1: t\n"
                "**Trial:** python3 train.py\n\n"
                "## Planner Self-Check (completed)\n"
                "- everything verified\n")
        self.assertEqual(loop.field(body, "Trial"), "python3 train.py")


class TestUnparseablePlan(DriverCase):
    """The load-bearing half. phase_iterate computed `todo` from
    tickets() and could not tell "finished" from "unreadable", so a plan
    the driver could not parse produced `all_tickets_done` with nothing
    built -- $2.24 of planning, zero Generator sessions, and only the
    criteria gate standing between that and a reported success."""

    NO_TICKETS = "# Plan\n\nJust prose. No tickets the driver can see.\n"

    def test_iterate_escalates_instead_of_claiming_all_done(self):
        (self.tmp / "Plan.md").write_text(self.NO_TICKETS)
        cfg = self.write_goal()
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        kinds = [e["event"] for e in self.events()]
        self.assertIn("escalate", kinds)
        self.assertNotIn("all_tickets_done", kinds)
        self.assertNotEqual(st["phase"], "final_eval",
                            "an unreadable plan must not reach the "
                            "final gate as if the work were done")
        self.assertEqual(calls, [], "nothing may be spent on this path")

    def test_a_genuinely_finished_plan_is_still_all_done(self):
        """The guard must not break the real terminating case."""
        done = PLAN
        for tid in ("Phase 1, Step 1", "Phase 1, Step 2"):
            done = done.replace(f"### {tid}:", f"### {tid} [x]:")
        (self.tmp / "Plan.md").write_text(done)
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertIn("all_tickets_done",
                      [e["event"] for e in self.events()])
        self.assertEqual(st["phase"], "final_eval")

    def test_planning_stops_before_paying_for_a_contract_review(self):
        """The cheapest place to catch it: the Planner has just run, the
        Evaluator has not. Reaching the human gate with an unreadable
        plan wasted a review AND the human's time."""
        cfg = self.write_goal()
        loop.claude = lambda _st, role, *a, **k: (
            (self.tmp / "Plan.md").write_text(self.NO_TICKETS) or "")
        st = {"phase": "plan", "iteration": 0, "spent_usd": 0.0}
        with self.assertRaises(SystemExit):
            loop.phase_plan(cfg, st)
        self.assertNotEqual(st.get("phase"), "contract_review")
        self.assertTrue(any(e["event"] == "escalate"
                            for e in self.events()))

    def test_a_missing_plan_escalates_too(self):
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: ""
        with self.assertRaises(SystemExit):
            loop.phase_plan(cfg, {"phase": "plan", "spent_usd": 0.0})
        self.assertTrue(any(e["event"] == "escalate"
                            for e in self.events()))


class TestHumanFacingOutput(DriverCase):
    """journal/feedback-inbox.md 2026-07-30, items 4 and 5: a message
    that exists to make a human act was formatted as a log line."""

    def test_an_escalation_is_not_truncated_in_status(self):
        long = ("generator stopped: " + "x" * 300 + " END")
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 1,
                               "started_epoch": loop.time.time()})
        loop.event("escalate", detail=long)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status({})
        out = buf.getvalue()
        self.assertIn("END", out, "the reason ends mid-word otherwise")
        self.assertIn("generator stopped", out)

    def test_a_stop_report_is_cut_at_a_word_boundary(self):
        """Printing the detail in full exposed where it was cut: the
        driver stores rep[-400:], which opened mid-word."""
        (self.tmp / "Plan.md").write_text(PLAN)
        report = ("prologue " * 80) + "boundary denial explained. " \
                 "STATUS: stopped"
        loop.claude = lambda *a, **k: report
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        esc = [e for e in self.events() if e["event"] == "escalate"][0]
        said = esc["detail"].split("generator stopped: ", 1)[1]
        self.assertTrue(said.startswith("prologue"),
                        f"starts mid-word: {said[:30]!r}")
        self.assertIn("boundary denial explained", said)

    def test_a_short_report_is_not_clipped_at_all(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: "needs a decision. STATUS: stopped"
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        esc = [e for e in self.events() if e["event"] == "escalate"][0]
        self.assertIn("needs a decision.", esc["detail"])

    def test_routine_events_stay_one_line(self):
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 1,
                               "started_epoch": loop.time.time()})
        loop.event("criterion", detail="ok   " + "y" * 300)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status({})
        self.assertNotIn("y" * 100, buf.getvalue(),
                         "a scannable log line stays truncated")


class TestGitCommitIsChecked(DriverCase):
    """v8.1: sh() ignores return codes, so a commit that failed left
    HEAD alone and git_commit returned the PREVIOUS sha -- the driver
    marked the ticket done and reported a loop whose work never entered
    git."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")

    def refuse_commits(self):
        h = self.tmp / ".git" / "hooks" / "pre-commit"
        h.parent.mkdir(parents=True, exist_ok=True)
        h.write_text("#!/bin/sh\nexit 1\n")
        h.chmod(0o755)

    def test_successful_commit_returns_a_new_sha(self):
        (self.tmp / "a.txt").write_text("2")
        head = loop.sh("git rev-parse HEAD").stdout.strip()
        sha = loop.git_commit("feat: change")
        self.assertTrue(sha)
        self.assertFalse(head.startswith(sha))
        self.assertNotIn("commit_failed",
                         [e["event"] for e in self.events()])

    def test_refused_commit_returns_empty_and_is_reported(self):
        self.refuse_commits()
        (self.tmp / "a.txt").write_text("3")
        self.assertEqual(loop.git_commit("feat: refused"), "")
        self.assertIn("commit_failed",
                      [e["event"] for e in self.events()])

    def test_nothing_to_commit_is_not_a_sha(self):
        self.assertEqual(loop.git_commit("feat: noop"), "")


class TestPassRequiresACommit(DriverCase):
    """A PASS whose work never reached git is not a PASS."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def test_failed_commit_escalates_and_keeps_the_ticket_runnable(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: ""          # commit did not land

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        self.assertNotIn("[x]", (self.tmp / "Plan.md").read_text(),
                         "an uncommitted ticket must stay runnable")
        self.assertTrue(any(e["event"] == "escalate"
                            for e in self.events()))
        self.assertNotEqual(st.get("phase"), "final_eval")


class TestStart(DriverCase):
    """Stage 0: `loop.py start` replaces six manual steps across two
    terminals. It SPAWNS rather than re-execs -- require_isolation()
    refuses to relocate the process that owns every commit, and that
    judgement stands."""

    def setUp(self):
        super().setUp()
        d = self.tmp / ".claude" / "driver"
        d.mkdir(parents=True, exist_ok=True)
        (d / "loop.py").write_text("#")
        loop.time = FakeClock()                 # skip the liveness wait

    def capture_launch(self, survives=True):
        """Intercept ONLY the driver's launch; preflight and git go
        through subprocess for real."""
        seen = {}
        real = loop.subprocess

        def popen(cmd, **k):
            if isinstance(cmd, list) and ".claude/driver/loop.py" in cmd:
                seen.update(cmd=cmd, **k)
                return types.SimpleNamespace(
                    pid=4242, poll=lambda: None if survives else 1)
            return real.Popen(cmd, **k)
        loop.subprocess = types.SimpleNamespace(
            run=real.run, Popen=popen, STDOUT=real.STDOUT,
            DEVNULL=real.DEVNULL, TimeoutExpired=real.TimeoutExpired)
        self.addCleanup(setattr, loop, "subprocess", real)
        return seen

    def test_slug_is_branch_safe(self):
        self.assertEqual(loop.slug({"goal": "Run TMMLU+ & write report"}),
                         "run-tmmlu-write-report")
        self.assertEqual(loop.slug({}), "loop")
        self.assertEqual(loop.slug({"goal": "!!!"}), "loop")

    def test_notify_gap_names_the_missing_push(self):
        self.assertIn("notify.sh", loop.notify_gap())
        loop.NOTIFY.parent.mkdir(parents=True, exist_ok=True)
        loop.NOTIFY.write_text("#")
        self.assertEqual(loop.notify_gap(), "")

    def test_launches_detached_with_the_project_dir_pinned(self):
        """preview.4 (T1): no tmux -- its own session, output appended to
        logs/driver.log, `tail -f` to watch, `loop.py stop` to stop."""
        seen = self.capture_launch()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_start({"goal": "toy goal"}, allow_here=True)
        self.assertEqual(seen["cmd"][1:], [".claude/driver/loop.py",
                                           "--here"])
        self.assertTrue(seen["start_new_session"])
        self.assertEqual(seen["cwd"], str(self.tmp))
        # An inherited CLAUDE_PROJECT_DIR would point the child at the
        # PRIMARY tree, so it is pinned explicitly rather than inferred.
        self.assertEqual(seen["env"]["CLAUDE_PROJECT_DIR"], str(self.tmp))
        self.assertTrue(seen["stdout"].name.endswith("logs/driver.log"))
        self.assertIn("tail -f", out.getvalue())
        self.assertIn("loop.py stop", out.getvalue())
        self.assertNotIn("tmux", out.getvalue())

    def test_preflight_runs_before_anything_is_created(self):
        """`check` failing and `start` succeeding is a contradiction."""
        seen = self.capture_launch()
        cfg = {"goal": "toy goal",
               "preflight": [{"name": "impossible", "run": "exit 1"}]}
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_start(cfg, allow_here=True)
        self.assertNotIn("cmd", seen, "the driver must not be launched")

    def test_a_driver_that_dies_immediately_is_reported(self):
        self.capture_launch(survives=False)
        (self.tmp / "logs").mkdir(exist_ok=True)
        (self.tmp / "logs" / "driver.log").write_text(
            "!! LOOP NOT STARTED\nPreflight failed.\n")
        buf = io.StringIO()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(buf):
                loop.phase_start({"goal": "toy goal"}, allow_here=True)

    def test_refuses_a_target_without_the_machinery(self):
        (self.tmp / ".claude" / "driver" / "loop.py").unlink()
        self.capture_launch()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_start({"goal": "toy goal"}, allow_here=True)

    def test_stop_ends_the_driver_and_its_session(self):
        """preview.4 (T1): `loop.py stop` replaces killing the tmux
        session; a real detached driver stand-in is stopped, and the
        lock is free again for `start` to resume."""
        code = ("import sys, time; sys.argv=['x']; sys.path.insert(0, %r); "
                "import loop; loop.ROOT=loop.Path(%r); loop.hold_driver_lock();"
                " print('up', flush=True); time.sleep(60)"
                % (str(HERE), str(self.tmp)))
        proc = subprocess.Popen([sys.executable, "-c", code], text=True,
                                stdout=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "up")
        loop.time = time                        # the stop waits for real
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_stop()
        self.assertIn(f"stopped the driver (pid {proc.pid})", out.getvalue())
        self.assertIsNotNone(proc.wait(timeout=10))
        self.assertEqual(loop.driver_running(), "")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_stop()
        self.assertIn("No driver is running here", out.getvalue())

    def test_stop_lets_the_driver_kill_its_trial(self):
        """preview.4 live: a trial runs in its own session; SIGTERM must
        unwind the driver like Ctrl-C so the trial is killed with it."""
        code = ("import os, signal, subprocess, sys, time; sys.argv=['x'];"
                " sys.path.insert(0, %r); import loop; loop.ROOT=loop.Path(%r);"
                " signal.signal(signal.SIGTERM, loop._terminated);"
                " loop.hold_driver_lock();"
                " t = subprocess.Popen(['sleep', '120'], start_new_session=True)\n"
                "try:\n print(t.pid, flush=True); time.sleep(120)\n"
                "finally:\n os.killpg(t.pid, signal.SIGTERM)"
                % (str(HERE), str(self.tmp)))
        proc = subprocess.Popen([sys.executable, "-c", code], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        trial = int(proc.stdout.readline())
        loop.time = time
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_stop()
        proc.wait(timeout=10)
        time.sleep(0.5)
        alive = subprocess.run(["ps", "-o", "stat=", "-p", str(trial)],
                               text=True, capture_output=True).stdout.strip()
        self.assertTrue(alive == "" or alive.startswith("Z"), alive)

    # 8.3.3: one driver per tree
    def test_a_second_driver_in_the_same_tree_dies(self):
        loop.hold_driver_lock()
        self.assertRegex(loop.driver_running(), r"^pid \d+ since ")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.hold_driver_lock()
        self.assertIn("already running in this tree", err.getvalue())
        self._drop_driver_locks()
        self.assertEqual(loop.driver_running(), "")
        loop.hold_driver_lock()                 # free again once released

    def test_the_lock_is_released_when_the_driver_process_dies(self):
        code = ("import sys; sys.argv=['x']; sys.path.insert(0, %r); "
                "import loop; loop.ROOT=loop.Path(%r); loop.hold_driver_lock()"
                % (str(HERE), str(self.tmp)))
        r = subprocess.run([sys.executable, "-c", code], text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(loop.driver_running(), "")

    def test_start_refuses_a_tree_whose_driver_is_running(self):
        seen = self.capture_launch()
        loop.hold_driver_lock()
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.phase_start({"goal": "toy goal"}, allow_here=True)
        self.assertIn("already running", err.getvalue())
        self.assertNotIn("cmd", seen, "the driver must not be launched")

    def test_start_refuses_another_goals_unfinished_loop(self):
        seen = self.capture_launch()
        target = self.tmp.parent / f"{self.tmp.name}-loop"
        target.mkdir()
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        (target / "goal-state.json").write_text("{}")
        goal_a = md_contract("Goal", {"goal": "goal A"})
        (target / "Goal.md").write_text(goal_a)
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.phase_start({"goal": "goal B"}, allow_here=False)
        self.assertIn("'goal A'", err.getvalue())
        self.assertNotIn("cmd", seen, "the driver must not be launched")
        self.assertEqual((target / "Goal.md").read_text(), goal_a,
                         "nothing was seeded over it")

    def test_same_goal_or_a_closed_loop_is_not_refused(self):
        target = self.tmp / "wt"
        target.mkdir()
        (target / "Goal.md").write_text(md_contract("Goal",
                                                    {"goal": "goal A"}))
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal B"}),
                         "", "signed off: no goal-state.json")
        (target / "goal-state.json").write_text("{}")
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal A"}),
                         "", "same goal, e.g. budgets edited")
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal B"}),
                         "goal A")


class TestStatusView(DriverCase):
    """v8.1 dumped loop-state.json raw, which answers none of the four
    questions a human actually has: where is it, is it stuck, how much
    has it burned, does it need me?"""

    def render(self, cfg):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        return buf.getvalue()

    def test_empty_tree_says_so_instead_of_printing_braces(self):
        self.assertIn("Nothing has run", self.render({}))

    def test_shows_progress_criteria_budgets_and_the_pending_gate(self):
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN.replace(
            "### Phase 1, Step 1:", "### Phase 1, Step 1 [x]:"))
        self.results({"metrics": {"acc": 0.5}})
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 3,
                               "replans": 0, "spent_usd": 4.0,
                               "gpu_hours": 0.0,
                               "current_ticket": "Phase 1, Step 2",
                               "started_epoch": loop.time.time(),
                               "started": "2026-07-30T00:00:00+00:00"})
        out = self.render(cfg)
        self.assertIn("1/2 done", out)
        self.assertIn("[x] Phase 1, Step 1", out)
        self.assertIn("[ ] Phase 1, Step 2", out)
        self.assertIn("ok   acc", out)
        self.assertIn("3 / 8", out)              # iterations vs cap
        self.assertIn("$4.00 / $10.00", out)     # spend vs cap

    def test_survives_a_state_with_no_plan_and_no_criteria(self):
        loop.save(loop.STATE, {"phase": "plan"})
        out = self.render({})
        self.assertIn("phase     plan", out)
        self.assertNotIn("WAITING FOR YOU", out)


class TestAuthGate(DriverCase):
    """v8.1: an unauthenticated CLI was invisible. Every session returned
    a normal envelope reading "Not logged in", so the loop burned four
    no-op sessions and escalated with "plan failed contract review
    twice" -- a reason with no relationship to the cause."""

    def setUp(self):
        super().setUp()
        loop.require_cli = REAL_REQUIRE_CLI     # DriverCase stubs it out

    def stub_auth(self, stdout, exc=None):
        real = loop.subprocess

        def run(cmd, **k):
            if exc:
                raise exc
            return types.SimpleNamespace(returncode=0, stdout=stdout,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT,
            DEVNULL=real.DEVNULL, TimeoutExpired=real.TimeoutExpired)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))

    def test_dies_when_not_logged_in(self):
        self.stub_auth('{"loggedIn": false, "authMethod": "none"}')
        with self.assertRaises(SystemExit):
            loop.require_cli()

    def test_passes_when_logged_in(self):
        self.stub_auth('{"loggedIn": true, "authMethod": "oauth"}')
        loop.require_cli()

    def test_dies_when_the_cli_is_missing(self):
        self.stub_auth("", exc=FileNotFoundError())
        with self.assertRaises(SystemExit):
            loop.require_cli()

    def test_unreadable_answer_does_not_block_a_working_loop(self):
        # a future format change must not ground the fleet: the sessions
        # themselves are still the real gate.
        self.stub_auth("some new human-readable output")
        loop.require_cli()


class TestFindLoop(DriverCase):
    """`start` runs in the primary tree, the loop runs in a worktree.
    status/approve typed where you ran start must still find it."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")
        self.wt = self.tmp.parent / (self.tmp.name + "-loop")
        self.addCleanup(shutil.rmtree, self.wt, ignore_errors=True)

    def add_worktree(self, with_state=True):
        loop.sh(f"git worktree add -q {self.wt} -b loop/x")
        if with_state:
            (self.wt / "loop-state.json").write_text('{"phase": "gate"}')

    def test_uses_this_tree_when_it_has_the_state(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        self.assertEqual(loop.find_loop(), self.tmp)

    def test_finds_the_loop_in_a_sibling_worktree(self):
        self.add_worktree()
        self.assertEqual(loop.find_loop(), self.wt)

    def test_falls_back_to_here_when_no_loop_exists_anywhere(self):
        self.add_worktree(with_state=False)
        self.assertEqual(loop.find_loop(), self.tmp)

    def test_rebind_moves_every_path(self):
        loop.rebind(self.wt)
        self.addCleanup(use_root, self.tmp)
        self.assertEqual(loop.STATE, self.wt / "loop-state.json")
        self.assertEqual(loop.APPROVALS, self.wt / "approvals")
        self.assertEqual(loop.GOAL_MD, self.wt / "Goal.md")
        self.assertEqual(loop.FINDINGS, self.wt / "Findings.md")


class TestObservability(DriverCase):
    """A silent phase and a dead driver used to render identically."""

    def test_every_session_leaves_a_heartbeat(self):
        self.write_goal()
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.5,
                                   "result": "ok"})),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        loop.claude({}, "planner", "p")
        starts = [e for e in self.events() if e["event"] == "session"]
        self.assertEqual(len(starts), 1)
        self.assertIn("planner", starts[0]["detail"])

    def test_planner_reports_how_many_tickets_it_wrote(self):
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: (
            (self.tmp / "Plan.md").write_text(PLAN) or "")
        loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertEqual(planned[0]["detail"], "2 tickets")

    def test_a_planner_that_wrote_nothing_says_so(self):
        # v8.1.4: it still SAYS so, and now it also stops -- there is
        # nothing downstream that can do anything useful with no plan.
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: ""
        with self.assertRaises(SystemExit):
            loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertIn("NO Plan.md", planned[0]["detail"])

    def test_status_reports_a_dead_driver(self):
        cfg = self.write_goal()
        loop.save(loop.STATE, {"phase": "contract_review"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        self.assertIn("not running", buf.getvalue())

    def test_status_reports_a_live_driver_and_its_idle_time(self):
        cfg = self.write_goal()
        loop.hold_driver_lock()                       # the driver is up
        self.addCleanup(self._drop_driver_locks)
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("loop_start", detail="x")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        out = buf.getvalue()
        self.assertIn(f"running (pid {os.getpid()} since", out)
        self.assertIn("last event 0m ago", out)


class TestDriverArtifactsStayOutOfCommits(DriverCase):
    """v8.1.5: every `feat(loop):` commit carried the driver's own
    bookkeeping.

    Toy run 4 (2026-07-30, ~/cdd-toy4-loop): commit adb77cf "feat(loop):
    Phase 1, Step 2 CLI" staged events.jsonl, loop-state.json and two
    journal/traces/*.jsonl alongside src/wordfreq/cli.py. governance.md
    section 5 lists all three as ephemeral and GITIGNORED, but nothing
    ever ensured the entries existed -- run-logging.md section 1 makes
    the Planner ensure `logs/`, and these had no owner at all.
    """

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")

    def test_entries_are_created_when_there_is_no_gitignore(self):
        loop.ensure_gitignore()
        body = (self.tmp / ".gitignore").read_text()
        for p in loop.DRIVER_IGNORED:
            self.assertIn(p, body)

    def test_existing_entries_are_kept_and_never_duplicated(self):
        (self.tmp / ".gitignore").write_text("logs/\nevents.jsonl\n")
        loop.ensure_gitignore()
        lines = [l.strip() for l in
                 (self.tmp / ".gitignore").read_text().splitlines()]
        self.assertIn("logs/", lines)
        # 8.2.2: the driver's own two root files are anchored, and a
        # line an earlier driver wrote is rewritten, not duplicated.
        self.assertEqual(lines.count("/events.jsonl"), 1)
        self.assertNotIn("events.jsonl", lines)
        self.assertIn("/loop-state.json", lines)

    def test_it_is_idempotent(self):
        loop.ensure_gitignore()
        first = (self.tmp / ".gitignore").read_text()
        loop.ensure_gitignore()
        self.assertEqual(first, (self.tmp / ".gitignore").read_text())

    def test_a_feature_commit_does_not_carry_loop_bookkeeping(self):
        """The defect as observed, end to end."""
        loop.ensure_gitignore()
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("iteration", detail="Phase 1, Step 2")
        trace = self.tmp / "journal" / "traces" / "s.jsonl"
        trace.parent.mkdir(parents=True)
        trace.write_text('{"raw": "transcript"}\n')
        src = self.tmp / "src" / "cli.py"
        src.parent.mkdir(parents=True)
        src.write_text("print('hi')\n")

        self.assertTrue(loop.git_commit("feat(loop): Phase 1, Step 2"))
        staged = loop.sh("git show --stat --name-only HEAD").stdout
        self.assertIn("src/cli.py", staged)
        for p in ("events.jsonl", "loop-state.json", "journal/traces"):
            self.assertNotIn(p, staged)


class TestTrialLogPerAttempt(DriverCase):
    """v8.1.5: a RETRY destroyed the evidence that caused it.

    Observed live, first experiment toy run (2026-07-30). The trial log
    was named `logs/trial-<iteration>.log` and opened "w", but run_trial
    is called once per ATTEMPT, not per iteration. Attempt 1 died on a
    `nan_loss` the Monitor classified INTERVENE; attempt 2 relaunched
    and truncated the log to 9 lines. The only surviving record of why
    the loop retried was the ledger's one-line reason -- the log tail
    the Monitor actually judged was gone.

    Appending would be worse, not better: the Monitor reads the tail,
    so a relaunch would inherit the previous attempt's failure lines and
    could classify a healthy run as crashing. One file per attempt.
    """

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_each_attempt_writes_its_own_log(self):
        cfg = self.write_goal()
        st = {"iteration": 1}
        loop.run_trial("T", "**Trial:** echo first attempt\n"
                            "**Monitor Profile:** none", st, cfg, 1)
        loop.run_trial("T", "**Trial:** echo second attempt\n"
                            "**Monitor Profile:** none", st, cfg, 2)
        logs = sorted(p.name for p in (self.tmp / "logs").glob("trial-*"))
        self.assertEqual(logs, ["trial-1-1.log", "trial-1-2.log"])
        self.assertIn("first attempt",
                      (self.tmp / "logs" / "trial-1-1.log").read_text())

    def test_the_generator_is_not_handed_a_path_the_driver_truncates(self):
        """The latent half: phase_iterate told the Generator to tee its
        ticket output to the same `logs/trial-<iteration>.log` the trial
        then reopened "w"."""
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN)
        self.results({"metrics": {"acc": 0.5}})
        prompts = []

        def fake(_st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        loop.git_commit = lambda msg: "abc1234"
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        gen = [p for r, p in prompts if r == "generator"]
        self.assertTrue(gen)
        for p in gen:
            self.assertNotIn("logs/trial-", p,
                             "the driver handed the Generator a log "
                             "path it truncates for the trial")


class TestReplanIsAnEvent(DriverCase):
    """v8.1.5: a REPLAN left no trace in the event feed.

    First experiment toy run (2026-07-30). The loop replanned once, and
    `events.jsonl` recorded a second `approval_request` whose gate string
    happened to read "replan" -- nothing else. `retry`, `trial_killed`,
    `regression`, `ticket_done`, `escalate` and `goal_reached` all emit;
    the single most expensive transition the driver makes, throwing away
    a plan and buying a whole fresh Planner plus a second contract
    review, did not. `phase_status()` renders events, so a user watching
    the feed could not see that a replan had happened at all.
    """

    def test_a_replan_emits_an_event_naming_its_reason(self):
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN)
        (self.tmp / "Evaluation.md").write_text("# findings")
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        loop.wait_approval = lambda st, name, detail: None
        seen = [0]

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                if "contract review" in prompt:
                    v = "OK"                  # the replan's re-gate
                else:
                    seen[0] += 1
                    v = "REPLAN" if seen[0] == 1 else "PASS"
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": v,
                     "reason": "approach exhausted: lr=0.5 ruled out"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)

        replans = [e for e in self.events() if e["event"] == "replan"]
        self.assertTrue(replans, "a REPLAN must be visible in the feed")
        self.assertIn("exhausted", replans[0]["detail"])
        self.assertEqual(replans[0].get("n"), 1)


class TestKillReachesTheTrial(DriverCase):
    """v8.1.5: `trial_killed` was a claim the driver could not back up.

    First experiment toy run (2026-07-30), reconstructed from the event
    timestamps. The trial started ~15:03:59; the Monitor classified
    INTERVENE and the driver logged `trial_killed` at 15:05:10. The
    trial log then went on to gain `step 20/40` and `FATAL: loss
    diverged to nan` -- lines the harness prints at trial_start+100s,
    i.e. ~15:05:39, twenty-nine seconds AFTER the driver said it had
    killed the run.

    Cause: `Popen(cmd, shell=True)` makes the shell the direct child,
    and the Planner's Trial field is `train.py && report.py`, which no
    shell can optimise into an exec. `proc.kill()` therefore reaped the
    shell and orphaned the trainer. In the toy that was harmless -- the
    injected fault aborted it 30s later. On a real experiment goal the
    driver would report a kill, launch the RETRY's trial, and leave two
    trials on one GPU with the "dead" one still holding its memory.

    Same family as the trial exit code and the unchecked git_commit:
    assuming an external process did what we asked because nobody
    looked.
    """

    def test_intervene_kills_the_process_behind_the_shell(self):
        import time as real_time

        class Clock(FakeClock):
            def sleep(self, _sec):
                real_time.sleep(0.8)      # let the child really start
                self.t += self.step

        loop.time = Clock(step=60)        # first sleep reaches the poll
        pid_file = self.tmp / "child.pid"
        # `true &&` forces a real shell: a bare single command is exec'd
        # by sh, which would hide the defect entirely.
        body = ("**Trial:** true && python3 -c \""
                "import os, time, pathlib; "
                f"pathlib.Path(r'{pid_file}').write_text(str(os.getpid()));"
                " print('loss=nan', flush=True); time.sleep(30)\"\n"
                "**Monitor Profile:** kill_on: loss=nan")
        cfg = self.write_goal(monitor={"interval_min": 1})

        self.assertFalse(loop.run_trial("T", body, {"iteration": 1}, cfg))
        self.assertTrue(pid_file.exists(), "the child never started -- "
                        "the test proves nothing")
        pid = int(pid_file.read_text())
        real_time.sleep(0.3)
        with self.assertRaises(
                OSError,
                msg=f"pid {pid} survived the kill: the driver reaped the "
                    f"shell and orphaned the trial"):
            os.kill(pid, 0)


# ---------- v8.1.6: the 2026-07-31 live-run defects --------------------

TRIAL_PLAN = """# Plan

### Phase 1, Step 1: Only ticket
**Boundary:** src/
**Trial:** exit 1
"""


class LiveRunCase(DriverCase):
    """Shared setUp for the six defects the first live run exposed
    (journal/from-tmmluplus-eval-retro-20260731.md). A real git repo,
    because tree_fingerprint() is the evidence for two of them."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.time = FakeClock(step=0.0)     # trials never reach a poll
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")
        loop.git_commit = lambda msg: "deadbee"

    def fresh_state(self, **over):
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started": "2026-07-31T02:26:06+00:00",
              "started_epoch": loop.time.time()}
        st.update(over)
        return st


class TestRetryCarriesTheVerdict(LiveRunCase):
    """Problem 3: the retry dispatch was the ticket body and nothing
    else, so attempt 2 was byte-for-byte the prompt that just failed.
    Three sessions, zero bytes changed, then ESCALATE."""

    def run_with(self, verdicts):
        prompts = []
        seq = list(verdicts)

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                prompts.append(prompt)
                (self.tmp / f"gen{len(prompts)}.txt").write_text("x")
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(seq.pop(0)))
            return "done"
        loop.claude = fake
        self.results({"metrics": {"acc": 0.5}})
        loop.phase_iterate(self.write_goal(), self.fresh_state())
        return prompts

    def test_the_second_attempt_is_told_why_the_first_failed(self):
        p = self.run_with([
            {"verdict": "RETRY", "reason": "aggregate-check.json is stale",
             "evidence": ["rows=2, expected 1"]},
            {"verdict": "PASS", "reason": "ok"},
            {"verdict": "PASS", "reason": "ok"}])
        self.assertNotIn("attempt", p[0].split("Ticket log")[0].lower(),
                         "attempt 1 has no prior verdict to carry")
        self.assertIn("attempt 2", p[1])
        self.assertIn("aggregate-check.json is stale", p[1])
        self.assertIn("rows=2, expected 1", p[1])

    def test_a_retry_with_no_evidence_still_dispatches(self):
        p = self.run_with([{"verdict": "RETRY", "reason": "just no"},
                           {"verdict": "PASS", "reason": "ok"},
                           {"verdict": "PASS", "reason": "ok"}])
        self.assertIn("just no", p[1])
        self.assertIn("(none)", p[1])


class TestNoOpSessionIsNotRetryable(LiveRunCase):
    """Problem 4: nothing compared the tree before and after a dispatch,
    so a session that could not possibly succeed still spent attempts 2
    and 3 -- and the Evaluator audit each one bought."""

    def drive(self, writes: bool, plan=None, verdict=None):
        (self.tmp / "Plan.md").write_text(plan or PLAN)
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "generator" and writes:
                (self.tmp / f"gen{len(calls)}.txt").write_text("x")
            if role == "evaluator":
                # v8.1.16: the retry cap is adjudicated; this suite is
                # about the no-op backstop, so the adjudicator declines
                # to extend the cap (TestRetryCapIsAdjudicated covers it).
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE", "reason": "cap"}
                    if "retry-cap" in prompt else
                    verdict or {"verdict": "RETRY", "reason": "stale"}))
            return "done"
        loop.claude = fake
        self.results({"metrics": {"acc": 0.5}})
        loop.phase_iterate(self.write_goal(), self.fresh_state())
        return calls

    def test_a_second_no_op_escalates_instead_of_buying_a_third(self):
        calls = self.drive(writes=False)
        self.assertEqual(calls.count("generator"), 2,
                         "attempt 3 was dispatched after two no-ops")
        self.assertTrue(any(e["event"] == "no_op_session"
                            for e in self.events()))
        self.assertEqual(self.ledger()[-1]["verdict"], "ESCALATE")

    def test_the_first_no_op_is_forgiven_because_attempt_2_is_new(self):
        """Attempt 2 carries the verdict attempt 1 never saw, so it has
        genuinely new input -- escalating at the first no-op would throw
        away the fix v8.1.6 just bought."""
        calls = self.drive(writes=False)
        self.assertGreaterEqual(calls.count("generator"), 2)
        self.assertNotIn("no_op_session",
                         [e["event"] for e in self.events()[:3]])

    def test_a_session_that_wrote_something_keeps_all_three_attempts(self):
        calls = self.drive(writes=True)
        self.assertEqual(calls.count("generator"), 3)
        self.assertFalse(any(e["event"] == "no_op_session"
                             for e in self.events()))

    def test_a_failed_trial_is_not_a_no_op_failure(self):
        """The RETRY a dead trial buys is a RELAUNCH of an unchanged
        config -- exactly the case where the Generator should write
        nothing (loop-protocol.md section 5)."""
        calls = self.drive(writes=False, plan=TRIAL_PLAN)
        self.assertEqual(calls.count("generator"), 3)
        self.assertFalse(any(e["event"] == "no_op_session"
                             for e in self.events()))


class TestFirstGreenIsAudited(LiveRunCase):
    """Problem 2: under `final-pass`, six of seven tickets were PASSed on
    the deterministic gate alone. Three criteria went green at iteration
    3 on a unit-test fixture and nothing with provenance judgement looked
    at them until iteration 8."""

    def drive(self, st, make_green: bool):
        roles, prompts = [], []

        def fake(_st, role, prompt, *a, **k):
            roles.append(role)
            prompts.append(prompt)
            if role == "generator" and make_green:
                self.results({"metrics": {"acc": 0.5}})
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "audited"}))
            return "done"
        loop.claude = fake
        loop.phase_iterate(self.write_goal(
            evaluation_cadence="final-pass"), st)
        return roles, prompts

    def test_a_criterion_going_green_buys_an_audit(self):
        roles, prompts = self.drive(self.fresh_state(), make_green=True)
        self.assertIn("evaluator", roles,
                      "a criterion first went green and nothing audited it")
        self.assertTrue(any(e["event"] == "first_green"
                            for e in self.events()))
        audit = [p for p, r in zip(prompts, roles) if r == "evaluator"][0]
        self.assertIn("FIRST", audit)
        self.assertIn("acc", audit)

    def test_an_unchanged_green_still_defers(self):
        """The saving that `final-pass` exists for is intact: only the
        LAST ticket buys an audit when nothing changed colour."""
        self.results({"metrics": {"acc": 0.5}})
        roles, _ = self.drive(
            self.fresh_state(criteria_green=["acc@results/out.json"]),
            make_green=False)
        self.assertEqual(roles, ["generator", "generator", "evaluator"])
        self.assertIn("deferred", str(self.ledger()[0]["reason"]))
        self.assertFalse(any(e["event"] == "first_green"
                             for e in self.events()))


class TestPlanEvidenceOwnership(DriverCase):
    """Problem 1: `results/` was a whole-directory Boundary entry on four
    tickets. A schema-module ticket therefore had write access to the
    file its criteria are read from, and its test fixture wrote one."""

    TWO_OWNERS = """# Plan

### Phase 1, Step 1: Schema module
**Boundary:** src/schema.py, results/
**Run Command:** pytest

### Phase 1, Step 2: The harness
**Boundary:** src/run.py, results/out.json
**Run Command:** python3 src/run.py
"""
    TREE_ONLY = """# Plan

### Phase 1, Step 1: The harness
**Boundary:** src/run.py, results/
**Run Command:** python3 src/run.py
"""
    NAMED = """# Plan

### Phase 1, Step 1: The harness
**Boundary:** `src/run.py`, `results/out.json`
**Run Command:** python3 src/run.py
"""
    NO_OWNER = """# Plan

### Phase 1, Step 1: The reporter
**Boundary:** bench/report.py
**Trial:** python3 bench/train.py && python3 bench/report.py
"""

    def test_two_tickets_that_can_write_the_evidence_are_rejected(self):
        p = loop.plan_problems(self.write_goal(), self.TWO_OWNERS)
        self.assertEqual(len(p), 1)
        self.assertIn("2 tickets", p[0])
        self.assertIn("Phase 1, Step 1", p[0])
        self.assertIn("Phase 1, Step 2", p[0])

    def test_a_tree_entry_is_rejected_in_favour_of_the_file(self):
        p = loop.plan_problems(self.write_goal(), self.TREE_ONLY)
        self.assertEqual(len(p), 1)
        self.assertIn("Name the file, not the tree", p[0])

    def test_one_ticket_naming_the_file_is_accepted(self):
        self.assertEqual(loop.plan_problems(self.write_goal(),
                                            self.NAMED), [])

    def test_no_owner_is_legal(self):
        """On an experiment goal the DRIVER launches the trial, so the
        metrics file is written by no session and belongs in no
        Boundary. Requiring an owner would fail every correct plan."""
        self.assertEqual(loop.plan_problems(self.write_goal(),
                                            self.NO_OWNER), [])

    def test_a_bulleted_boundary_is_still_read(self):
        plan = ("# Plan\n\n### Phase 1, Step 1: T\n**Boundary:**\n"
                "- src/a.py\n- results/\n**Run Command:** true\n")
        self.assertTrue(loop.plan_problems(self.write_goal(), plan))

    def test_the_gate_runs_before_the_evaluator_is_paid(self):
        (self.tmp / "Plan.md").write_text(self.TWO_OWNERS)
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "planner":                  # "fixes" the plan
                (self.tmp / "Plan.md").write_text(self.NAMED)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return ""
        loop.claude = fake
        st = {}
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls, ["planner", "evaluator"],
                         "the rejected plan was reviewed anyway")
        self.assertEqual(st["phase"], "gate")
        self.assertTrue(any(e["event"] == "plan_rejected"
                            for e in self.events()))

    def test_a_plan_that_never_gets_fixed_escalates(self):
        (self.tmp / "Plan.md").write_text(self.TWO_OWNERS)
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})
        self.assertNotIn("evaluator", calls,
                         "never pay to review a plan a gate rejected")
        esc = [e for e in self.events() if e["event"] == "escalate"][-1]
        self.assertIn("evidence", esc["detail"])


class TestBudgetHotReload(DriverCase):
    """Problem 8 / habits: cfg was read once at startup, so raising a cap
    meant killing tmux -- and a restart costs an iteration."""

    def test_a_raised_cap_is_picked_up_mid_loop(self):
        cfg = {"budgets": {"max_usd": 25}, "criteria": []}
        self.write_goal(budgets={"max_usd": 50})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 50)
        self.assertTrue(any(e["event"] == "budgets_updated"
                            for e in self.events()))

    def test_the_contract_itself_is_not_reloaded(self):
        """Budgets are the user's dial; criteria are frozen
        (loop-protocol.md section 4)."""
        cfg = {"budgets": {"max_usd": 25},
               "criteria": [{"metric": "acc", "op": ">", "value": 0.9,
                             "source": "results/out.json"}]}
        self.write_goal(budgets={"max_usd": 50},
                        criteria=[{"metric": "acc", "op": ">", "value": 0.0,
                                   "source": "results/out.json"}])
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.9)

    def test_a_corrupt_goal_file_keeps_the_caps(self):
        cfg = {"budgets": {"max_usd": 25}}
        loop.EXPERIMENT.write_text("## Contract\n```json\n{not json\n```\n")
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 25)

    def test_an_unchanged_file_is_not_an_event(self):
        cfg = {"budgets": {"max_usd": 50}}
        self.write_goal(budgets={"max_usd": 50})
        loop.reload_budgets(cfg)
        self.assertFalse(any(e["event"] == "budgets_updated"
                             for e in self.events()))


class TestJournalRecord(DriverCase):
    """Problem 6: CLAUDE.md and governance.md both said the driver
    appends a loop record. `grep -n journal loop.py` returned comments
    and one reminder string."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 1, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "PASS", "reason": "clean",
             "evidence": [], "criteria": []}) + "\n")

    def state(self, **over):
        st = {"phase": "done", "iteration": 3, "replans": 1,
              "spent_usd": 32.85, "started": "2026-07-31T10:22:18+00:00",
              "started_epoch": loop.time.time()}
        st.update(over)
        return st

    def test_the_record_names_the_loop_and_its_numbers(self):
        cfg = self.write_goal(type="build", goal="prove the pipeline")
        p = loop.write_journal(cfg, self.state())
        self.assertEqual(p.name, "20260731-102218-build.md")
        text = p.read_text()
        for needle in ("prove the pipeline", "32.85", "Phase 1, Step 1",
                       "## Feedback", "## Criteria"):
            self.assertIn(needle, text)

    def test_the_record_separates_human_latency_from_runtime(self):
        """v8.1.9: "too many human interruptions" was the 2026-08-02
        retro's headline complaint and the record carried no number for
        it -- 0.9h of driver runtime says nothing about the seven times
        a person had to be fetched. calendar - runtime is that number."""
        cfg = self.write_goal()
        loop.event("escalate", detail="needs a human")
        st = self.state(run_hours=0.5,
                        started_epoch=loop.time.time() - 4 * 3600)
        text = loop.write_journal(cfg, st).read_text()
        self.assertIn("driver runtime: 0.5h", text)
        self.assertRegex(text, r"elapsed: 4\.0h calendar — 3\.5h")

    def test_an_escalation_is_recorded_too(self):
        """The loops that most need a record are the ones that do not
        finish -- writing only on `done` would have missed the run this
        whole release comes from."""
        cfg = self.write_goal()
        loop.event("escalate", detail="forged evidence at Step 7")
        p = loop.write_journal(cfg, self.state(phase="iterate"))
        self.assertIn("forged evidence at Step 7", p.read_text())

    def test_the_driver_writes_one_even_when_a_phase_dies(self):
        cfg = self.write_goal(type="build")
        loop.save(loop.GSTATE, {
            "kind": "goal", "goal": "test goal", "phase": "experiment",
            "started": loop.now(), "started_epoch": loop.time.time(),
            "run_hours": 0.0, "run_epoch": None, "spent_usd": 0.0,
            "gpu_hours": 0.0, "declarations": [], "caps": {},
            "findings_at_start": "",
            "experiments": [{"n": 1, "title": "test goal", "answers": "U1",
                             "why": "", "outcome": "running",
                             "started": loop.now()}]})
        loop.claude = lambda *a, **k: ""
        self.addCleanup(setattr, loop, "phase_plan", loop.phase_plan)
        loop.phase_plan = lambda *a, **k: sys.exit(1)
        argv, sys.argv = sys.argv, ["loop.py", "--here"]
        self.addCleanup(setattr, sys, "argv", argv)

        class Quiet(io.StringIO):
            def reconfigure(self, **_kw):     # main() line-buffers stdout
                pass
        with contextlib.redirect_stdout(Quiet()):
            with self.assertRaises(SystemExit):
                loop.main()
        self.assertTrue(list((self.tmp / "journal").glob("*-build.md")),
                        "a driver that died left no record at all")


class TestLoopModeHasNoAskPhase(unittest.TestCase):
    """v8.1.8: the mode skills are 7.0-era and open with an INTERACTIVE
    Ask phase ending in "STOP. Loop until the user says 'proceed to
    spec'" -- an instruction a headless loop Planner cannot follow and
    cannot safely ignore. Nobody knew what it did when it read one,
    because the only harness that could find out (the toy) copied no
    skills/ at all (journal/retro-20260731-toy-816.md, problem 5).

    The rule lives in cdd-planner.md, which the loop Planner always
    reads; every skill that still tells someone to halt must point at
    it, or a model reading the skill top-down hits the contradiction
    with nothing to resolve it."""

    REPO = HERE.parent.parent
    RULE = "In loop mode there is no Ask phase and no halt"

    @staticmethod
    def flat(path):
        """One line, single-spaced -- these files wrap at 72 columns, so
        a cross-reference is routinely split across two lines."""
        return " ".join(path.read_text().split())

    def test_the_planner_states_the_rule(self):
        self.assertIn(self.RULE,
                      self.flat(self.REPO / ".claude" / "agents"
                                / "cdd-planner.md"))

    def test_every_halting_skill_points_at_it(self):
        for skill in sorted((self.REPO / "skills").glob("mode-*/SKILL.md")):
            text = self.flat(skill)
            if not re.search(r"\*\*(?:Step \d+: )?Halt", text):
                continue                    # nothing to halt for
            self.assertIn(self.RULE, text,
                          f"{skill.parent.name} tells the Planner to "
                          f"halt and never says what loop mode does "
                          f"instead")

    def test_the_scaffolders_deploy_what_the_readme_promises(self):
        """A smoke test that copies less than a deployment proves the
        driver, not the framework."""
        for sh_name in ("toy_project.sh", "toy_experiment.sh"):
            src = (HERE / sh_name).read_text()
            for part in ('"$FW/.claude"', '"$FW/skills"', '"$FW/CLAUDE.md"'):
                self.assertIn(part, src, f"{sh_name} does not copy {part}")


class TestPlannerGoalTypeMapping(unittest.TestCase):
    """v8.1.5: `phase_plan()` prompts the Planner with a goal TYPE --
    "the mode skill for goal type 'experiment'" -- and cdd-planner.md
    told it to load `skills/mode-*/SKILL.md`. Only `mode-loop/SKILL.md`
    knows that `experiment` maps to `mode-modify`, and that file is the
    interactive Ask-phase skill, which a headless Planner never reads.

    Observed 2026-07-30, first experiment toy run: the Planner ran
    `find . -iname "*mode-experiment*"`, got nothing, and compensated by
    reading loop.py and enforce_authority.py in full to re-derive the
    driver's contract from source. The mapping is now stated where the
    Planner actually reads it, and these two cases keep it honest: every
    goal type the loop accepts is mapped, and every skill the mapping
    names exists on disk.
    """

    REPO = HERE.parent.parent
    PLANNER = REPO / ".claude" / "agents" / "cdd-planner.md"
    # the goal types [loop] accepts, per CLAUDE.md and mode-loop/SKILL.md
    GOAL_TYPES = ("build", "modify", "experiment", "migrate", "merge")

    def mapping(self):
        rows = re.findall(r"^\| `([a-z]+)` \| (.+?) \|$",
                          self.PLANNER.read_text(), re.M)
        return dict(rows)

    def test_every_goal_type_the_loop_accepts_is_mapped(self):
        table = self.mapping()
        for t in self.GOAL_TYPES:
            self.assertIn(t, table,
                          f"cdd-planner.md maps no mode skill for goal "
                          f"type {t!r}; the driver names the type and "
                          f"nothing else tells the Planner what to load")

    def test_every_skill_the_mapping_names_exists(self):
        named = set(re.findall(r"skills/(mode-[a-z]+)/SKILL\.md",
                               self.PLANNER.read_text()))
        self.assertTrue(named, "the mapping names no skill at all")
        for s in sorted(named):
            self.assertTrue((self.REPO / "skills" / s / "SKILL.md").exists(),
                            f"cdd-planner.md points the Planner at "
                            f"skills/{s}/SKILL.md, which does not exist")


class TestRuntimeClock(DriverCase):
    """v8.1.7: max_wall_hours meters DRIVER RUNTIME, not the calendar.

    2026-07-31 toy loop: 3.6h at the plan gate with the driver process
    dead; the approval landed and the next budget check escalated
    `budget exhausted: max_wall_hours` before one ticket ran, $0 spent
    since resume. The gate is pitched as approve-from-your-phone, so an
    overnight approval was guaranteed to escalate on resume.
    """

    def test_hours_spent_at_a_gate_are_not_billed(self):
        flag = self.tmp / "approvals" / "plan.approved"

        class Clock(FakeClock):
            def sleep(self, _sec):
                self.t += 4 * 3600          # the human slept on it
                flag.touch()
        loop.time = Clock()
        st = {}
        loop.clock_start(st)
        loop.wait_approval(st, "plan", "review it")
        self.assertLess(loop.wall_hours(st), 0.01)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}),
            "", "a four-hour approval must not exhaust a two-hour cap")

    def test_hours_spent_working_are_billed(self):
        loop.time = FakeClock()
        st = {}
        loop.clock_start(st)
        loop.time.t += 3 * 3600
        self.assertAlmostEqual(loop.wall_hours(st), 3.0, places=3)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}),
            "max_wall_hours")

    def test_time_between_runs_is_not_billed(self):
        """The driver was not running; nothing accrued."""
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        st = {"run_hours": 0.4, "run_epoch": None,
              "started_epoch": 1_000_000.0}
        self.assertAlmostEqual(loop.wall_hours(st), 0.4, places=3)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}),
            "")

    def test_a_crashed_run_is_closed_at_its_last_event(self):
        """A run that died left run_epoch open. Credit it only up to the
        last moment the driver can be PROVEN to have been alive --
        crediting the crash gap would restore the bug."""
        t0 = 1_000_000.0
        loop.EVENTS.write_text("")
        os.utime(loop.EVENTS, (t0 + 1800, t0 + 1800))
        loop.time = FakeClock(start=t0 + 10 * 3600)   # found 10h later
        st = {"run_epoch": t0, "run_hours": 0.0}
        loop.clock_start(st)
        self.assertAlmostEqual(st["run_hours"], 0.5, places=2)

    def test_a_finished_loop_does_not_keep_billing_itself(self):
        """Found by the 8.1.7 shakedown run: the driver exited with
        run_epoch still open, so every later `status` on a loop that had
        already reported `done` billed it for the calendar time since --
        the reading this whole mechanism exists to remove."""
        t0 = 1_000_000.0
        loop.EVENTS.write_text("")
        os.utime(loop.EVENTS, (t0 + 1800, t0 + 1800))   # died at +30min
        st = {"run_epoch": t0, "run_hours": 0.0}
        loop.time = FakeClock(start=t0 + 20 * 3600)     # read 20h later
        self.assertAlmostEqual(loop.wall_hours(st, live=False), 0.5,
                               places=2)
        self.assertAlmostEqual(loop.wall_hours(st), 20.0, places=1,
                               msg="a LIVE driver is billed to now")
        loop.clock_stop(st)
        self.assertIsNone(st["run_epoch"])

    def test_status_separates_calendar_age_from_metered_runtime(self):
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        loop.save(loop.STATE, {"phase": "gate", "iteration": 1,
                               "started": "2026-07-31T05:04:00+00:00",
                               "started_epoch": 1_000_000.0,
                               "run_hours": 0.4, "run_epoch": None})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(self.write_goal(
                budgets={"max_iterations": 8, "max_usd": 10,
                         "max_wall_hours": 2}))
        out = buf.getvalue()
        self.assertIn("30.0h ago", out)          # calendar, informational
        self.assertIn("runtime     0.4h / 2.0h", out)   # what is metered

    def test_the_approval_event_names_its_gate(self):
        """It rendered as a bare "approved:" -- the one event confirming
        a gate cleared named nothing. 8.4.0-preview: it clears itself."""
        self.assertTrue(loop.auto_gate({"contract": "OK after 0 "
                                                    "revision(s)"}, "plan"))
        approved = [e for e in self.events() if e["event"] == "approved"]
        self.assertEqual(len(approved), 1)
        self.assertIn("plan", approved[0].get("detail", ""))


class TestPregateBudgetCeiling(DriverCase):
    """v8.1.7: contract review is bounded by MONEY as well as rounds.

    MAX_REVISIONS was the only bound and budget_exceeded() was never
    consulted between rounds, so a review could eat an arbitrary share
    of max_usd before the human gate -- the one place the user can still
    intervene cheaply. 2026-07-31: $5.48, 59% of the loop's spend, six
    sessions, zero tickets dispatched.
    """

    def spender(self, calls, verdict="REVISE", usd=3.0):
        def fake(st, role, prompt, *a, **k):
            calls.append(role)
            st["spent_usd"] = st.get("spent_usd", 0.0) + usd
            loop.VERDICT.write_text(json.dumps({"verdict": verdict}))
            return ""
        return fake

    def test_rounds_stop_once_the_pregate_share_is_gone(self):
        calls = []
        loop.claude = self.spender(calls)
        st = {}
        loop.phase_contract_review(self.write_goal(), st)   # cap $10
        self.assertEqual(st["phase"], "gate",
                         "the plan goes to the human, who reviews free")
        self.assertEqual(calls, ["evaluator", "planner"],
                         "a third round costs money nobody budgeted")
        self.assertIn("contract_review_halted",
                      [e["event"] for e in self.events()])

    def test_the_first_review_is_always_bought(self):
        """Skipping it would not bound a cost -- it would delete the
        safety gate and hand an unreviewed plan to a human who is being
        asked to approve, not to audit."""
        calls = []
        loop.claude = self.spender(calls, verdict="OK")
        st = {"spent_usd": 9.5}                      # already over half
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls.count("evaluator"), 1)
        self.assertEqual(st["phase"], "gate")

    def test_a_hard_breach_escalates_rather_than_gating(self):
        calls = []
        loop.claude = self.spender(calls)
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(),
                                       {"spent_usd": 10.0})
        self.assertEqual(calls, [], "nothing is bought past the cap")
        self.assertTrue(any(e["event"] == "escalate" and
                            "contract review" in e.get("detail", "")
                            for e in self.events()))

    def test_the_gate_banner_reports_the_review_state(self):
        """A gate that misreports what it hands you is worse than no
        gate: the banner used to assert "contract-reviewed" always."""
        calls = []
        loop.claude = self.spender(calls, verdict="OK", usd=0.5)
        st = {}
        loop.phase_contract_review(self.write_goal(), st)
        self.assertIn("OK", st["contract"])
        calls.clear()
        loop.claude = self.spender(calls)
        st2 = {}
        loop.phase_contract_review(self.write_goal(), st2)
        self.assertIn("NOT completed", st2["contract"])


class TestPregateFlush(DriverCase):
    """v8.1.7: the plan phase's artifacts are committed at the gate.

    The driver commits `git add -A` and nothing flushed between the
    Planner and the first ticket, so 2026-07-31's
    `feat(loop): Phase 1, Step 1 Environment Setup` also carried
    Plan.md, Evaluation.md, verdict.json, Architecture.md, the user's
    goal.json edit and the journal record. Three authors, one commit,
    titled after one ticket -- and it made the Evaluator's per-ticket
    Boundary audit unpassable as stated.
    """

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        loop.ensure_gitignore()      # as main() does, before any commit
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")

    def test_pregate_artifacts_get_their_own_commit(self):
        (self.tmp / "Plan.md").write_text("### Phase 1, Step 1: X\n")
        (self.tmp / "Evaluation.md").write_text("audit\n")
        sha = loop.flush_pregate("plan approved")
        self.assertTrue(sha)
        msg = loop.sh("git log -1 --pretty=%B").stdout
        self.assertTrue(msg.startswith("plan(loop): plan approved"))
        self.assertIn("Plan.md", msg)
        self.assertIn("plan_committed",
                      [e["event"] for e in self.events()])

    def test_the_next_ticket_commit_carries_only_its_ticket(self):
        (self.tmp / "Plan.md").write_text("### Phase 1, Step 1: X\n")
        loop.flush_pregate("plan approved")
        (self.tmp / "src.py").write_text("x = 1\n")
        loop.git_commit("feat(loop): Phase 1, Step 1")
        touched = loop.sh(
            "git show --stat --name-only --pretty= HEAD").stdout.split()
        self.assertEqual(touched, ["src.py"])

    def test_a_clean_tree_is_not_committed(self):
        head = loop.sh("git rev-parse HEAD").stdout.strip()
        self.assertEqual(loop.flush_pregate("plan approved"), "")
        self.assertEqual(loop.sh("git rev-parse HEAD").stdout.strip(),
                         head)


class TestHookArrowIsNotARedirect(HookCaller, unittest.TestCase):
    """v8.1.7: the shell-write scanner read the `>` of a Python return
    annotation as a redirect, denying `def f(x: str) -> int:` and naming
    `int:` as the write target. Failing CLOSED on legal work is strictly
    worse than the documented heredoc blind spot, which only fails open
    -- and it is what pushed the 2026-07-31 Evaluator into editing its
    repro copies instead of stopping."""

    def test_return_annotations_are_not_write_targets(self):
        hook = load_hook()
        for cmd in ("def f(x: str) -> int:",
                    "    def run_tests(self) -> dict:",
                    "python3 -c 'lambda a -> b'"):
            self.assertEqual(hook.bash_write_targets(cmd), [], cmd)

    def test_real_redirects_still_resolve(self):
        hook = load_hook()
        self.assertEqual(hook.bash_write_targets("echo x > Plan.md"),
                         ["Plan.md"])
        self.assertEqual(hook.bash_write_targets("cat a >> b.txt"),
                         ["b.txt"])
        self.assertEqual(hook.bash_write_targets("pytest -q 2> err.txt"),
                         ["err.txt"])
        self.assertEqual(
            hook.bash_write_targets("pytest 2>&1 | tee logs/run.log"),
            ["logs/run.log"])


# ---------- v8.1.11: the eight aibench hotfixes, brought home ----------

class TestHookFalsePositivesFromAibench(HookCaller, unittest.TestCase):
    """Every case here denied a READ-ONLY action during loops 1-8 of the
    aibench deployment (2026-08-02 .. 2026-08-18). That retro measured
    the class: 8 of 19 escalations, 42% of every reason the loop stopped,
    and most killed an Evaluator mid-audit -- so the loop paid for the
    session twice (journal/from-aibench-retro-20260818.md, failure class
    1; patches in journal/hotfixes/).

    The fixes were written one live loop at a time and NONE of them
    shipped with a test, which is why the class kept recurring after two
    of them had already landed. Each test below pins the false positive
    that was fixed AND the real denial next to it, because every one of
    these fixes narrows a net that is load-bearing.
    """

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- 3d2271e: redirect syntax read as a write TARGET -------------

    def test_bare_redirect_token_is_not_a_write_target(self):
        """`tee logs/latest.log > /dev/null` -- a ticket's mandated Run
        Command -- handed the bare `>` to the role decision as a file
        named '>'."""
        for cmd in ("pytest -q | tee logs/latest.log > /dev/null",
                    "echo hi | tee logs/a.log >/dev/null 2>&1"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_dev_null_is_never_a_target(self):
        self.assertNotIn("/dev/null",
                         hook.bash_write_targets("rm -f x > /dev/null"))

    # ---- 2c51532: `>=` and heredoc bodies ---------------------------

    def test_ge_comparison_is_not_a_redirect(self):
        """A read-only Evaluator heredoc doing `if s['reward'] >= 1` was
        denied as a shell write to '=1'."""
        self.assertEqual(hook.bash_write_targets("if s['reward'] >= 1:"),
                         [])
        self.assertEqual(
            self.bash("evaluator", "awk '$2 >= 1 {print}' logs/a.log"),
            self.ALLOW)

    def test_heredoc_body_is_data_not_shell(self):
        """The docstring has always declared heredocs out of scope --
        fail OPEN. Scanning their lines made them fail CLOSED instead:
        the code contradicting its own contract."""
        cmd = ("python3 - <<'PY'\n"
               "open('Architecture.md').read()\n"
               "x = 1 > 0\n"
               "PY")
        self.assertEqual(hook.bash_write_targets(cmd), [])

    # ---- be7fe1b: a quoted `>` is literal ---------------------------

    def test_quoted_span_holds_no_redirect(self):
        """`git show --format='%an <%ae>%n...'` denied a read-only
        Evaluator as a write to '%n%ad%n%s%n'."""
        self.assertEqual(
            self.bash("evaluator",
                      "git show -s --format='%an <%ae>%n%ad' HEAD"),
            self.ALLOW)

    def test_a_quoted_write_target_is_still_caught(self):
        """The blanking is scoped to spans that CONTAIN shell
        metacharacters, so quoting a target does not launder it."""
        self.assertEqual(self.bash("generator", "tee 'Plan.md' < a"),
                         self.DENY)

    # ---- 975a946: the git net spanned LINES -------------------------

    def test_git_net_does_not_span_lines(self):
        """A read-only `git log` on one line and a bare `add` anywhere
        later in the same multi-line Bash batch matched as one command.
        Nine denials and a killed audit at loop 6, ticket 1."""
        self.assertEqual(
            self.bash("evaluator",
                      "git log --oneline -3\n"
                      "echo 'now add up the rows'\n"
                      "wc -l results/*.json"),
            self.ALLOW)

    def test_git_writes_still_denied_after_the_narrowing(self):
        for cmd in ("git commit -m x", "git add -A", "git  checkout main",
                    "cd /tmp && git push", "git tag v1.0",
                    "git stash", "git worktree add ../x"):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    # ---- e7cd02b / 8cd5a8b: listing forms, redirect or not ----------

    def test_git_listing_forms_are_reads(self):
        for cmd in ("git tag", "git tag -l", "git tag -l 'v8.*'",
                    "git tag -n1", "git stash list", "git stash show",
                    "git worktree list", "git worktree list 2>&1",
                    "git tag | head -5"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    # ---- v8.1.14: a quoted span is not a command --------------------

    def test_echo_label_naming_git_is_not_a_git_command(self):
        """The exact command that killed contract review round 3 of
        aibench loop 11 (2026-08-19 06:17). Every part of it is
        read-only; the real `git worktree list` is scrubbed by
        GIT_READONLY and the ECHO LABEL next to it was not."""
        self.assertEqual(
            self.bash("evaluator",
                      'ls && echo "--- results/repro ---" '
                      '&& ls -la results/repro 2>&1 | head '
                      '&& echo "--- git worktree ---" '
                      '&& git worktree list && pwd'),
            self.ALLOW)

    def test_a_quoted_git_write_as_an_argument_is_data(self):
        """Same class, other shapes: grepping a log for a git command,
        and a heading in single quotes."""
        for cmd in ('grep -c "git commit" logs/driver.log',
                    "echo '--- git add ---'",
                    'printf "%s\n" "git push origin main"'):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_a_real_git_write_with_a_quoted_argument_is_still_denied(self):
        """Blanking quoted spans must not blank the command itself."""
        for cmd in ('git commit -m "wip: something"',
                    "git commit -m 'wip'",
                    'git checkout -b "loop/x"'):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    def test_interpreter_escape_in_quotes_is_knowingly_out_of_scope(self):
        """ASSERTS A HOLE, so it is visible rather than discovered.

        `sh -c "git push"` executes its quoted argument, so blanking
        quoted spans fails OPEN on it. That is an interpreter escape --
        out of scope by the module docstring exactly like `python3 -c`
        -- and adversarial containment is the VM plus the worktree
        (loop-protocol.md #3). If this test ever needs to flip, the fix
        is to confine the process, not to grow a shell parser here."""
        self.assertEqual(self.bash("evaluator", 'sh -c "git push"'),
                         self.ALLOW)

    # ---- 2bac8fd: redirects are not positional arguments ------------

    def test_redirect_is_not_a_copy_destination(self):
        """`cp -a a.log /tmp/b.log 2>/dev/null` handed `2>/dev/null` to
        the trailing-argument rule as its destination."""
        self.assertEqual(
            self.bash("evaluator", "cp -a logs/a.log /tmp/b.log 2>/dev/null"),
            self.ALLOW)

    def test_stripping_redirects_did_not_leak_the_real_target(self):
        """The same bug LEAKED in the other direction: in `cp a.txt
        Architecture.md > /dev/null` the trailing argument was
        `/dev/null`, so the write to a core file was never decided."""
        self.assertEqual(
            self.bash("generator", "cp a.txt Architecture.md > /dev/null"),
            self.DENY)


class TestHookScratchCarveOut(unittest.TestCase):
    """dc16955 (hook hunk): `Write: /tmp/...` was denied while the same
    write through the shell was allowed -- a rule that depends on which
    tool you reach for is not a rule. It stopped a provenance audit on
    the very iteration where five criteria first went green, because
    cdd-evaluator.md REQUIRES reconstructing prior states in /tmp.

    The two v8.1.11 corrections are pinned here: the carve-out is
    decided on the RESOLVED path (the reviewing Evaluator's own
    non-blocking finding F3), and it is two-sided, so a project rooted
    in /tmp is not one big exemption.
    """

    def call(self, role, path, root):
        # 8.2.3: an empty Boundary admits nothing, so the ticket here
        # names `src/` -- what these cases mean by "an ordinary file".
        env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": root}
        return subprocess.run(
            [sys.executable, str(HOOK)], env=env, text=True,
            input=json.dumps({"tool_name": "Write",
                              "tool_input": {"file_path": path,
                                             "content": "x"}}),
            capture_output=True).returncode

    def test_tmp_scratch_allowed_for_every_role(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            for role in ("evaluator", "generator", "planner"):
                self.assertEqual(
                    self.call(role, "/tmp/evaluator_recheck.py", d), 0, role)

    def test_symlink_out_of_tmp_is_decided_on_the_target(self):
        """F3, filed by the Evaluator that reviewed the carve-out:
        `abspath` follows nothing, so /tmp/x -> <repo>/Architecture.md
        read as scratch and was permitted."""
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            (Path(d) / "Architecture.md").write_text("# arch\n")
            link = Path(tempfile.mkdtemp()) / "sneaky"
            link.symlink_to(Path(d) / "Architecture.md")
            self.addCleanup(shutil.rmtree, link.parent, ignore_errors=True)
            self.assertEqual(self.call("generator", str(link), d), 2)

    def test_a_project_rooted_in_tmp_is_not_one_big_carve_out(self):
        """Scratch means outside the REPO. The one-sided prefix check
        exempted every core file of any tree living under /tmp -- a CI
        checkout, or toy_project.sh pointed at /tmp -- and silently."""
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            self.assertEqual(
                self.call("generator", str(Path(d) / "Architecture.md"), d),
                2)
            self.assertEqual(
                self.call("generator", str(Path(d) / "src" / "a.py"), d), 0)


# ---------- v8.1.12: what a criterion IS, and when it is evidence ------

class TestCriterionIdentity(DriverCase):
    """A criterion was identified by its bare metric name, so two
    measuring the same quantity in different files were one entry in
    `criteria_green`. Live in three loops of the aibench deployment:
    loop 2 carried six criteria under four names, loop 5 thirteen under
    nine (`accuracy` and `n_samples` once per benchmark)
    (journal/from-aibench-retro-20260818.md, failure class 2)."""

    TWO_BENCHMARKS = [
        {"metric": "acc", "op": ">", "value": 0.0,
         "source": "results/a.json"},
        {"metric": "acc", "op": ">", "value": 0.0,
         "source": "results/b.json"},
    ]

    def test_same_metric_in_two_files_is_two_criteria(self):
        self.results({"metrics": {"acc": 0.5}}, "results/a.json")
        self.results({"metrics": {"acc": 0.5}}, "results/b.json")
        _, crit = loop.check_criteria(
            self.write_goal(criteria=self.TWO_BENCHMARKS))
        self.assertEqual({loop.crit_key(r) for r in crit},
                         {"acc@results/a.json", "acc@results/b.json"})

    def test_one_going_red_is_visible_while_the_other_stays_green(self):
        """The damage the collision hid: under bare names the green set
        still contained `acc` from the healthy benchmark, so the
        regression was invisible."""
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}}, "results/a.json")
        self.results({"metrics": {"acc": 0.5}}, "results/b.json")

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":                 # breaks ONE of them
                self.results({"metrics": {"acc": 0.0}}, "results/b.json")
            return "done"
        loop.claude = fake
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0,
              "criteria_green": ["acc@results/a.json",
                                 "acc@results/b.json"],
              "started_epoch": loop.time.time()}
        loop.phase_iterate(self.write_goal(
            criteria=self.TWO_BENCHMARKS,
            evaluation_cadence="final-pass"), st)
        regressions = [e for e in self.events() if e["event"] == "regression"]
        self.assertTrue(regressions)
        self.assertIn("acc@results/b.json", regressions[0]["detail"])
        self.assertNotIn("acc@results/a.json", regressions[0]["detail"])

    def test_pre_8_1_12_state_never_manufactures_a_regression(self):
        """A loop mid-flight over the upgrade has bare names in its
        state file. Dropping them costs at most one extra audit; keeping
        them would read as every criterion regressing at once."""
        self.assertEqual(loop.green_set({"criteria_green": ["acc"]}), set())
        self.assertEqual(
            loop.green_set({"criteria_green": ["acc", "acc@results/a.json"]}),
            {"acc@results/a.json"})


class TestCriteriaDue(DriverCase):
    """Loop 3 iteration 1 went first-green on `passed`/`failed` off loop
    2's committed `results/test-summary.json`, while running a runtime
    probe that writes no test summary. Loop 6 did the same and then paid
    twice: the stale file was cleared, the guard read green->red and
    forced a RETRY, and the Generator stopped to argue that the
    criterion was not its evidence to produce -- on ticket 1 of 9, in
    the loop that cost $70.89 and did not finish."""

    PLAN_LATER_OWNER = """# Plan

### Phase 1, Step 1: Runtime probe
**Boundary:** src/probe.py

### Phase 2, Step 2: Global regression test phase
**Boundary:** results/out.json
**Run Command:** pytest
"""

    def test_a_later_tickets_evidence_is_not_this_tickets_green(self):
        due = loop.criteria_due(self.write_goal(), self.PLAN_LATER_OWNER,
                                "Phase 1, Step 1")
        self.assertEqual(due, [(False, "Phase 2, Step 2")])

    def test_it_is_due_while_its_own_owner_runs(self):
        due = loop.criteria_due(self.write_goal(), self.PLAN_LATER_OWNER,
                                "Phase 2, Step 2")
        self.assertEqual(due, [(True, "Phase 2, Step 2")])

    def test_it_stays_due_once_its_owner_is_committed(self):
        plan = self.PLAN_LATER_OWNER.replace(
            "### Phase 2, Step 2:", "### Phase 2, Step 2 [x]:")
        due = loop.criteria_due(self.write_goal(), plan, "Phase 3, Step 1")
        self.assertEqual(due, [(True, "Phase 2, Step 2")])

    def test_an_unowned_criterion_is_always_due(self):
        """`experiment` goals: the DRIVER launches the trial, so its
        metrics file is in no Boundary. Deferring those would stall
        every correct experiment plan; evidence_gate() covers them."""
        plan = "# Plan\n\n### Phase 1, Step 1: T\n**Boundary:** logs/\n"
        self.assertEqual(loop.criteria_due(self.write_goal(), plan,
                                           "Phase 1, Step 1"),
                         [(True, None)])

    def test_stale_evidence_neither_greens_nor_regresses(self):
        """The whole loop-6 sequence, replayed end to end: a criterion
        owned by a later ticket reads green off a pre-loop file, then
        the file is cleared. Before v8.1.12 that was one false
        `first_green` and one RETRY on a `criteria regression`."""
        (self.tmp / "Plan.md").write_text(self.PLAN_LATER_OWNER)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.9}})     # the stale artifact
        cleared = {"n": 0}

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                cleared["n"] += 1
                if cleared["n"] == 1:               # the honest cleanup
                    (self.tmp / "results" / "out.json").unlink()
                else:
                    self.results({"metrics": {"acc": 0.9}})
                    # v8.1.16: the owner's Run Command ran (output gate)
                    (self.tmp / "logs" / "latest.log").write_text("ran")
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        ev = self.events()
        # ticket 1 never claims evidence it does not owe...
        self.assertFalse([e for e in ev if e["event"] == "first_green"
                          and e.get("ticket") in (None, "Phase 1, Step 1")
                          and "acc" in e["detail"]
                          and st["iteration"] == 1])
        # ...and clearing the stale file is not a regression.
        self.assertEqual([e for e in ev if e["event"] == "regression"], [])
        self.assertFalse([r for r in self.ledger()
                          if r["verdict"] == "RETRY"])
        self.assertTrue([e for e in ev if e["event"] == "criterion"
                         and e["detail"].startswith("pend")])


class TestEvidenceGate(DriverCase):
    """Loop 5 sat at its plan gate with four criteria already green off
    loop 4's committed records -- which carried the very harness pin
    that loop existed to replace. The control tower recorded that it
    could not even delete them: under the old bare-name guard that would
    have manufactured a regression and burned an iteration."""

    def test_a_fresh_loop_refuses_evidence_it_did_not_produce(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.9}})
        with self.assertRaises(SystemExit):
            loop.evidence_gate(cfg)
        self.assertTrue([e for e in self.events()
                         if e["event"] == "evidence_predates_loop"])

    def test_it_names_every_stale_source_once(self):
        cfg = self.write_goal(criteria=[
            {"metric": "passed", "op": ">=", "value": 1,
             "source": "results/out.json"},
            {"metric": "failed", "op": "==", "value": 0,
             "source": "results/out.json"},
        ])
        self.results({"metrics": {"passed": 3, "failed": 0}})
        with self.assertRaises(SystemExit):
            loop.evidence_gate(cfg)
        detail = [e for e in self.events()
                  if e["event"] == "evidence_predates_loop"][0]["detail"]
        self.assertEqual(detail, "results/out.json")

    def test_a_clean_tree_passes_silently(self):
        loop.evidence_gate(self.write_goal())
        self.assertEqual(self.events(), [])

    def test_a_unique_path_is_the_fix_the_message_asks_for(self):
        """What the gate is FOR: a per-loop path cannot pre-exist, so
        the check is free forever after."""
        self.results({"metrics": {"acc": 0.9}},
                     "results/20260814-run/out.json")
        loop.evidence_gate(self.write_goal(criteria=[
            {"metric": "acc", "op": ">", "value": 0.0,
             "source": "results/20260818-run/out.json"}]))
        self.assertEqual(self.events(), [])


# ---------- v8.1.13: loop 9 and loop 10 -------------------------------

class TestHookResolvesVariables(HookCaller, unittest.TestCase):
    """The false positive that survived 8.1.11 and fired again in loop 10
    (journal/from-aibench-retro-20260819.md), plus the fail-open that a
    mid-loop patch of this same defect shipped -- pinned here because the
    postmortem asks for it to be found by a test and not by a loop."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- the denial that started it ---------------------------------

    def test_evaluator_tmp_reconstruction_through_a_variable(self):
        """2026-08-19 03:55. The Evaluator's contract REQUIRES rebuilding
        a prior state under /tmp; the scan read `$M` as a repo-relative
        file named '$m'. This denial is what pushed the control tower
        into patching the hook under a running loop."""
        self.assertEqual(
            self.bash("evaluator",
                      'M=/tmp/eval-check; mkdir -p "$M"; cp -r src "$M/"'),
            self.ALLOW)

    def test_unresolvable_expansion_fails_open_as_documented(self):
        """`$(...)` is not something a pattern matcher can follow. The
        module docstring says expansion is out of scope and therefore
        fails OPEN -- the code used to fail CLOSED on it."""
        self.assertEqual(self.bash("evaluator",
                                   "D=$(mktemp -d); echo x > $D/f"),
                         self.ALLOW)

    # ---- the real denials the fix must not lose ---------------------

    def test_a_resolved_core_file_is_still_denied(self):
        for role in ("generator", "evaluator"):
            self.assertEqual(
                self.bash(role, "M=Architecture.md; echo x > $M"),
                self.DENY, role)

    def test_a_resolved_boundary_breach_is_still_denied(self):
        self.assertEqual(
            self.bash("generator", "M=src/other.py; echo x > $M",
                      boundary="src/mine.py"),
            self.LOGGED)
        self.assertEqual(
            self.bash("generator", "M=src/mine.py; echo x > $M",
                      boundary="src/mine.py"),
            self.ALLOW)

    def test_goal_json_through_a_variable_is_denied(self):
        """Belt and braces: the resolution decides it, and the loose
        co-occurrence net would have caught the name anyway."""
        for role in ("planner", "generator", "evaluator", "monitor"):
            self.assertEqual(self.bash(role, "M=goal.json; echo x > $M"),
                             self.DENY, role)

    # ---- the fail-open the mid-loop patch shipped -------------------

    def test_a_later_reassignment_cannot_re_decide_an_earlier_write(self):
        """THE regression case. The 2026-08-19 patch collected
        assignments with finditer, last-write-wins, so this command --
        which writes Architecture.md at runtime -- was ALLOWED because
        the hook saw the trailing `/tmp/ok`. Resolution is per segment,
        against what precedes it."""
        self.assertEqual(
            self.bash("evaluator",
                      "M=Architecture.md; echo x > $M; M=/tmp/ok"),
            self.DENY)

    def test_reverse_order_is_decided_the_same_way(self):
        """Its mirror: the write really does land in /tmp, and a
        reassignment after it does not make it a core-file write."""
        self.assertEqual(
            self.bash("evaluator",
                      "M=/tmp/ok; echo x > $M; M=Architecture.md"),
            self.ALLOW)

    def test_resolution_is_incremental_not_global(self):
        """Unit-level statement of the same rule, so a rewrite that keeps
        the end-to-end cases green by accident still fails."""
        self.assertEqual(
            hook.bash_write_targets(
                "M=Architecture.md; echo x > $M; M=/tmp/ok"),
            ["Architecture.md"])
        self.assertEqual(
            hook.bash_write_targets("M=/tmp/a; cp x $M; M=/tmp/b; cp y $M"),
            ["/tmp/a", "/tmp/b"])


class TestHookHeredocBodyIsDataOnEveryScan(HookCaller, unittest.TestCase):
    """2026-08-19 03:02: the Planner writing the file it OWNS with
    `cat > Plan.md <<'PLANEOF'` was denied "Git write commands are
    driver-only" -- prose in the plan body put `git` and a subcommand
    word on one line. v8.1.11 truncated heredocs inside
    bash_write_targets() only, so the git net and the loose net still
    read the body as shell."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    PLAN = ("cat > Plan.md <<'PLANEOF'\n"
            "# Plan\n"
            "Check the clone with git status and confirm it is clean.\n"
            "Criteria are read from goal.json by the driver; tee the run\n"
            "to logs/latest.log.\n"
            "PLANEOF")

    def test_planner_writes_its_own_file_through_a_heredoc(self):
        self.assertEqual(self.bash("planner", self.PLAN), self.ALLOW)

    def test_the_body_cannot_manufacture_a_goal_file_denial(self):
        """The loose net reads `goal.json` and `tee` in the body. Denying
        prose is the false positive; a real write is decided by target."""
        self.assertEqual(
            self.bash("planner", self.PLAN.replace("Plan.md", "Triage.md")),
            self.ALLOW)

    def test_a_real_git_write_before_the_heredoc_is_still_denied(self):
        self.assertEqual(
            self.bash("planner", "git add -A && " + self.PLAN), self.DENY)

    def test_a_real_target_before_the_heredoc_is_still_denied(self):
        self.assertEqual(
            self.bash("generator",
                      "echo x > Architecture.md; " + self.PLAN),
            self.DENY)

    def test_the_evaluator_still_cannot_write_a_plan(self):
        """The heredoc body is data; the redirect in front of it is not."""
        self.assertEqual(self.bash("evaluator", self.PLAN), self.DENY)


class TestSessionDeathIsNotAVerdict(DriverCase):
    """2026-08-18 17:10: the provenance Evaluator died on its first token
    with API Error 529 Overloaded and wrote nothing. The driver read the
    absent verdict.json as ESCALATE and stopped a loop whose 2.7h trial
    had already SUCCEEDED -- a human, a hand-made commit and a restart,
    and a restart costs an iteration
    (journal/from-aibench-retro-20260819.md, escalation 2)."""

    def setUp(self):
        super().setUp()
        self.write_goal()

    def stub_runs(self, *stdouts):
        """One dispatch per argument, in order. An empty stdout is a
        session that died: no output, non-zero exit."""
        seen = []
        real = loop.subprocess

        def run(*a, **k):
            out = stdouts[len(seen)] if len(seen) < len(stdouts) else ""
            seen.append(out)
            return types.SimpleNamespace(
                stdout=out, returncode=0 if out else 1,
                stderr="" if out else "API Error 529 Overloaded")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_a_dead_session_is_redispatched_once(self):
        ok = json.dumps({"total_cost_usd": 2.0, "result": "fine"})
        seen = self.stub_runs("", ok)
        st = {"spent_usd": 0.0}
        self.assertEqual(loop.claude(st, "evaluator", "p"), "fine")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.0)          # billed once
        self.assertFalse(st["session_died"])
        died = [e for e in self.events() if e["event"] == "session_died"]
        self.assertEqual(len(died), 1)
        self.assertIn("529", died[0]["detail"])

    def test_two_deaths_are_recorded_as_a_dead_session(self):
        seen = self.stub_runs("", "")
        st = {"spent_usd": 0.0}
        loop.claude(st, "evaluator", "p")
        self.assertEqual(len(seen), 2)                  # and not a third
        self.assertTrue(st["session_died"])
        self.assertEqual(len([e for e in self.events()
                              if e["event"] == "session_died"]), 2)

    def test_a_live_session_is_never_marked_dead(self):
        self.stub_runs(json.dumps({"total_cost_usd": 1.0, "result": "r"}))
        st = {"spent_usd": 0.0}
        loop.claude(st, "evaluator", "p")
        self.assertFalse(st["session_died"])
        self.assertEqual([e for e in self.events()
                          if e["event"] == "session_died"], [])

    def test_the_escalation_says_which_failure_it_was(self):
        """A dead session leaves the ticket's work intact and unjudged; a
        live session that wrote no verdict is a protocol failure. The
        human's next move differs, so the reason must too."""
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})

        def dead(st, role, *a, **k):
            st["session_died"] = role == "evaluator"
            return ""
        loop.claude = dead
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertTrue(any(e["event"] == "escalate" for e in self.events()))
        reason = self.ledger()[-1]["reason"]
        self.assertIn("died", reason)
        self.assertNotIn("missing verdict.json", reason)


class TestStopAdjudication(DriverCase):
    """v8.1.15. A Generator stop is adjudicated by one Evaluator
    session instead of auto-escalating. REPLAN fired zero times in
    fifteen deployed loops because its only entrance was a Mode-2
    verdict and a stop returned before any Evaluator ran
    (journal/retro-20260824-aibench.md, rec 3)."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        loop.wait_approval = lambda st, name, detail: None
        loop.flush_pregate = lambda what: "deadbee"
        self.results({"metrics": {"acc": 0.5}})

    def iterate_state(self):
        return {"phase": "iterate", "iteration": 0, "replans": 0,
                "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
                "started_epoch": loop.time.time()}

    def test_adjudicated_replan_reaches_the_replan_path(self):
        """Stop -> Mode 3 REPLAN -> fresh plan, contract review, gate --
        the same route an Evaluator Mode-2 REPLAN has always taken."""
        state = {"stopped_once": False}

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                if not state["stopped_once"]:
                    state["stopped_once"] = True
                    return "STATUS: stopped — spec contradicts Goal.md"
                return "done"
            if "Mode 3" in prompt:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "REPLAN",
                     "reason": "the plan reads a shape that is not there",
                     "evidence": ["Goal.md:15 vs Plan.md P1S1 Spec"]}))
            elif "Mode 1" in prompt:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "OK", "reason": "reviewed"}))
            elif "Mode 2" in prompt:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok",
                     "evidence": ["pytest: 3 passed"]}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertEqual(st["replans"], 1)
        self.assertEqual(st["phase"], "final_eval",
                         "the loop continues after the gated replan")
        self.assertTrue(any(e["event"] == "replan" for e in self.events()))
        self.assertTrue(any(e["event"] == "stop_adjudicated"
                            and "REPLAN" in e["detail"]
                            for e in self.events()))
        rows = [r for r in self.ledger() if r.get("stopped")]
        self.assertEqual(len(rows), 1, "the stop is a ledger row")
        self.assertEqual(rows[0]["verdict"], "REPLAN")

    def test_adjudicated_retry_carries_what_was_missed(self):
        """Stop -> Mode 3 RETRY -> the next Generator dispatch carries
        the adjudicator's reason (the v8.1.6 retry-carries-why path)."""
        prompts = []
        state = {"stopped_once": False}

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                prompts.append(prompt)
                if not state["stopped_once"]:
                    state["stopped_once"] = True
                    return "STATUS: stopped — thinks the spec is circular"
                return "done"
            if "Mode 3" in prompt:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "RETRY",
                     "reason": "step 2's input is written by step 1; "
                               "re-read the Depends On field"}))
            else:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": []}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertEqual(st["replans"], 0)
        self.assertIn("re-read the Depends On field", prompts[1],
                      "attempt 2 must carry the adjudicator's reason")
        self.assertEqual(st["phase"], "final_eval")

    def test_adjudicated_escalate_reaches_the_user(self):
        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                return "STATUS: stopped — goal.json itself is wrong"
            if "Mode 3" in prompt:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE",
                     "reason": "the defect implicates the goal contract"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertTrue(any(e["event"] == "escalate"
                            and "goal contract" in e["detail"]
                            for e in self.events()))
        self.assertNotIn("[x]", (self.tmp / "Plan.md").read_text())

    def test_dead_or_junk_adjudication_fails_closed(self):
        """An adjudicator that wrote nothing decides nothing: the stop
        escalates exactly as it did before v8.1.15 -- including the
        Generator's own stop report, which is the human's evidence."""
        loop.claude = lambda _st, role, *a, **k: (
            "STATUS: stopped — needs an architectural decision"
            if role == "generator" else "")
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        ev = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(ev)
        self.assertIn("needs an architectural decision", ev[0]["detail"])
        self.assertEqual(st["replans"], 0)


# ---------- 8.1.16: the two 2026-09-02 retros ---------------------------

class TestHookRetro20260902(HookCaller, unittest.TestCase):
    """journal/from-agentrl-retro-20260902.md problem 1 and
    journal/from-aibench-retro-20260902.md problem 2: ~110 denials
    across twelve loops, five sessions killed, one plan reshaped to
    route around the net. Two shapes behind nearly all of them -- a
    relative target under a `cd` decided against the repo root, and a
    token inside a quoted span read as a command -- plus the two listing
    forms and the escaped quote found on the way. Each false positive is
    pinned NEXT to the real denial beside it, because every one of these
    fixes narrows a net that is load-bearing."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- cd is tracked per segment, like assignments -----------------

    def test_cd_into_tmp_makes_relative_targets_scratch(self):
        for cmd in ("cd /tmp && echo x > notes.txt",
                    "cd /tmp && mkdir -p x && cp -r /repo/src x/",
                    "cd /tmp/eval && cd .. && echo hi > eval/x",
                    "M=/tmp/w; mkdir -p $M; cd $M && echo x > out.txt",
                    "(cd /tmp && tee scratch.txt < /dev/null)"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_position_is_the_rule(self):
        """A cd AFTER the write does not rebase it -- the reverse-order
        case the v8.1.13 assignment fix mandated for its class."""
        self.assertEqual(self.bash("generator",
                                   "echo x > Plan.md; cd /tmp", "src/"),
                         self.DENY)

    def test_cd_inside_the_repo_is_still_decided(self):
        self.assertEqual(self.bash("generator",
                                   "cd src && echo x > Plan.md", "src/"),
                         self.DENY)
        self.assertEqual(self.bash("generator",
                                   "cd tests && echo x > test_a.py",
                                   "tests/"), self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "cd tests && echo x > test_a.py",
                                   "src/"), self.LOGGED)

    def test_a_cd_and_a_dotdot_resolve_to_the_real_target(self):
        """The fail-CLOSED direction of the same fix. Before 8.1.16 this
        write to a core file was ALLOWED: `../../Architecture.md` decided
        against the repo root resolved outside the repo."""
        self.assertEqual(self.bash(
            "generator", "cd src/pkg && echo x > ../../Architecture.md",
            "src/"), self.DENY)

    def test_an_unfollowable_cd_fails_open_as_documented(self):
        """Pinned as a known gap: a cd the hook cannot resolve leaves
        every later RELATIVE target undecidable, and the module docstring
        says expansion fails OPEN. An absolute target needs no cwd."""
        self.assertEqual(self.bash("generator",
                                   "cd $UNSET && echo x > Plan.md", "src/"),
                         self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "cd $UNSET && echo x > /repo/Plan.md",
                                   "src/"), self.DENY)

    # ---- loose net: quoted spans are data ----------------------------

    def test_a_grep_pattern_naming_rm_is_not_a_write(self):
        cmd = 'grep -n "rm -rf\\|shutil\\." src/x.py loop-state.json'
        self.assertEqual(self.bash("evaluator", cmd), self.ALLOW)
        self.assertEqual(self.bash("evaluator", "rm loop-state.json"),
                         self.DENY, "the real rm is still caught")
        self.assertEqual(self.bash("evaluator", 'tee "goal.json" < x'),
                         self.DENY, "a quoted TARGET is still a target")

    # ---- escaped quotes ----------------------------------------------

    def test_an_escaped_quote_does_not_end_the_span(self):
        cmd = 'python3 -c "print(f\\"{x:>5}\\")"'
        self.assertEqual(self.bash("evaluator", cmd), self.ALLOW)
        self.assertEqual(self.bash("evaluator", cmd + " > Plan.md"),
                         self.DENY, "the redirect after it is real")

    # ---- listing forms take options ----------------------------------

    def test_listing_forms_take_options(self):
        for cmd in ("git worktree list --porcelain 2>&1 | head",
                    "git stash show -p", "git stash list --oneline"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)
        for cmd in ("git worktree add ../x", "git stash", "git stash pop"):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    # ---- one denial, one record --------------------------------------

    def test_a_multiline_command_is_one_denial_record(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "", "CLAUDE_PROJECT_DIR": d}
            cmd = "echo a\necho b\necho x > Architecture.md\necho c"
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                capture_output=True,
                input=json.dumps({"tool_name": "Bash",
                                  "tool_input": {"command": cmd}}))
            self.assertEqual(r.returncode, self.DENY)
            lines = (Path(d) / "logs" / "denials.log").read_text() \
                .splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("\\n", lines[0])


class TestDenialsAreCountedAsRecords(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 9: a log written by
    an older hook carries a command's newlines; a record starts with its
    timestamp."""

    def test_an_old_multiline_record_counts_once(self):
        (self.tmp / "logs" / "denials.log").write_text(
            "2026-09-01T10:00:00\tgenerator\tmsg\tBash: echo a\necho b\n"
            "2026-09-01T10:00:05\tevaluator\tmsg\tBash: x\n")
        self.assertEqual(loop.denials_seen(), 2)


class TestGpuCapZeroIsNoCap(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 5: `max_gpu_hours:
    0` escalated the OpenRouter smoke during its contract review."""

    def test_zero_is_not_breached_before_the_first_tick(self):
        cfg = {"budgets": {"max_gpu_hours": 0}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 0.0}, cfg), "")
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 9.0}, cfg), "")

    def test_a_positive_cap_still_trips(self):
        cfg = {"budgets": {"max_gpu_hours": 1}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 1.5}, cfg),
                         "max_gpu_hours")


class TestTrialRunsUnderBash(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 3: `shell=True` is
    /bin/sh, which is dash on Ubuntu, so a Trial using the framework's
    own `${BASH_SOURCE[0]}` idiom broke the moment a Phase became one."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_a_bash_only_idiom_runs(self):
        body = ("**Trial:** [[ -n ${BASH_VERSION:-} ]] && [[ 1 == 1 ]]\n"
                "**Monitor Profile:** none")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.write_goal()))


class TestSeedEnvAndVenv(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 7: three loops
    failed their own preflight on the first `start` because the
    worktree had no `.env` and no virtualenv."""

    def dirs(self):
        primary, wt = self.tmp / "primary", self.tmp / "wt"
        primary.mkdir(), wt.mkdir()
        return primary, wt

    def test_env_is_copied_and_the_venv_is_linked(self):
        primary, wt = self.dirs()
        (primary / ".env").write_text("KEY=secret\n")
        (primary / ".venv" / "bin").mkdir(parents=True)
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / ".env").read_text(), "KEY=secret\n")
        self.assertFalse((wt / ".env").is_symlink())
        self.assertTrue((wt / ".venv").is_symlink())
        self.assertTrue((wt / ".venv" / "bin").is_dir())

    def test_the_worktrees_own_copies_are_never_replaced(self):
        primary, wt = self.dirs()
        (primary / ".env").write_text("KEY=primary\n")
        (primary / "venv").mkdir()
        (wt / ".env").write_text("KEY=mine\n")
        (wt / "venv").mkdir()
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / ".env").read_text(), "KEY=mine\n")
        self.assertFalse((wt / "venv").is_symlink())

    def test_nothing_to_seed_seeds_nothing(self):
        primary, wt = self.dirs()
        loop.seed_goal_files(primary, wt)
        self.assertEqual(sorted(p.name for p in wt.iterdir()), [])


class TestJournalShowsDenialsAndNotes(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 2: the driver
    emitted `hook_denials` since 8.1.9 and the journal filtered it out,
    so ~90 denials were counted by hand. Plus the user's own `note`
    events, and the record saying what survives a rewrite."""

    def test_the_new_notable_events_reach_the_record(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.event("hook_denials",
                   detail="evaluator: 3 authority denial(s)")
        loop.event("note", detail="swapped SIM_MODEL by hand", by="user")
        loop.event("stop_adjudicated", detail="Phase 1, Step 1: REPLAN")
        loop.event("monitor_overruled", detail="INTERVENE on old noise")
        st = {"phase": "done", "iteration": 1, "replans": 0,
              "spent_usd": 1.0, "started": "2026-09-02T10:00:00+00:00",
              "started_epoch": loop.time.time()}
        text = loop.write_journal(self.write_goal(), st).read_text()
        for needle in ("hook_denials", "3 authority denial",
                       "swapped SIM_MODEL", "stop_adjudicated",
                       "monitor_overruled",
                       "Only the `## Feedback` block survives"):
            self.assertIn(needle, text)


class TestNoteCLI(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 4: every loop had
    a manual change made under the running driver and none was recorded
    at the moment it happened. `loop.py note "<text>"` is the record."""

    def note(self, *extra):
        return subprocess.run(
            [sys.executable, str(HERE / "loop.py"), "note", *extra],
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.tmp)},
            capture_output=True, text=True)

    def test_a_note_is_an_event_the_journal_shows(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        r = self.note("deleted iterations 1-4 checkpoints to free disk")
        self.assertEqual(r.returncode, 0, r.stderr)
        ev = [e for e in self.events() if e["event"] == "note"]
        self.assertEqual(len(ev), 1)
        self.assertIn("checkpoints", ev[0]["detail"])
        self.assertEqual(ev[0].get("by"), "user")

    def test_an_empty_note_is_refused(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        r = self.note()
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)
        self.assertEqual(self.events(), [])


class TestContractReviewIsRemembered(DriverCase):
    """journal/from-aibench-retro-20260819.md rec 6, owed since;
    journal/from-aibench-retro-20260902.md problem 8. A restart forgot
    every review round already bought: an OK plan was re-reviewed and a
    REVISE'd plan re-reviewed before being revised. The memory is for
    RESUME only -- within a run, reviews = revisions + 1 still holds."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def review(self, memo, planner_rewrites=False):
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            if role == "planner" and planner_rewrites:
                (self.tmp / "Plan.md").write_text(PLAN + "\n<!-- v2 -->\n")
            return ""
        loop.claude = fake
        st = {"spent_usd": 0.0, "review": memo}
        loop.phase_contract_review(self.write_goal(), st)
        return calls, st

    def test_an_ok_review_of_an_unchanged_plan_is_not_rebought(self):
        calls, st = self.review({"plan_hash": loop.plan_hash(),
                                 "verdict": "OK", "revision": 0})
        self.assertEqual(calls, [])
        self.assertEqual(st["phase"], "gate")
        self.assertTrue(any(e["event"] == "contract_review_reused"
                            for e in self.events()))

    def test_a_revise_of_an_unchanged_plan_buys_the_revision_not_the_review(self):
        calls, st = self.review({"plan_hash": loop.plan_hash(),
                                 "verdict": "REVISE", "revision": 1},
                                planner_rewrites=True)
        self.assertEqual(calls, ["planner", "evaluator"])
        self.assertEqual(st["phase"], "gate")

    def test_a_changed_plan_is_reviewed_afresh_and_remembered(self):
        calls, st = self.review({"plan_hash": "stale", "verdict": "OK",
                                 "revision": 0})
        self.assertEqual(calls, ["evaluator"])
        self.assertEqual(st["review"]["plan_hash"], loop.plan_hash())
        self.assertEqual(st["review"]["verdict"], "OK")

    def test_the_round_count_resumes_too(self):
        """A REVISE recorded at the last revision leaves nothing to buy:
        the restart escalates instead of granting two more rounds."""
        with self.assertRaises(SystemExit):
            self.review({"plan_hash": loop.plan_hash(), "verdict": "REVISE",
                         "revision": loop.MAX_REVISIONS})


OUTPUT_PLAN = """# Plan

### Phase 1, Step 1: Build the writer
**Output:** src/writer.py, results/out.json (the metrics file; read/write
of v1.0 data)
**Boundary:** src/, results/out.json
**Run Command:** python3 src/writer.py 2>&1 | tee logs/latest.log
"""


class TestOutputGate(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 3 (a ticket PASSed
    having produced nothing, three times in two loops) and
    journal/from-agentrl-retro-20260902.md problems 3 and 9 (an
    abandoned Run Command is the one case an unchanged retry is for)."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(OUTPUT_PLAN)
        loop.git_commit = lambda msg: "deadbee"

    def drive(self, generator):
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "generator":
                generator()
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE", "reason": "cap"}
                    if "retry-cap" in prompt else
                    {"verdict": "PASS", "reason": "ok", "evidence": []}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        return calls, st

    def ran(self):
        (self.tmp / "logs" / "latest.log").write_text("ran")

    def complete(self):
        (self.tmp / "src").mkdir(exist_ok=True)
        (self.tmp / "src" / "writer.py").write_text("print(1)")
        self.results({"metrics": {"acc": 0.5}})
        self.ran()

    def gates(self):
        return [e for e in self.events() if e["event"] == "output_gate"]

    def test_output_paths_come_from_prose_and_stay_inside_the_boundary(self):
        self.assertEqual(loop.output_paths(OUTPUT_PLAN),
                         ["src/writer.py", "results/out.json"])

    def test_a_missing_output_file_is_a_retry_and_buys_no_audit(self):
        def gen():
            self.results({"metrics": {"acc": 0.5}})
            self.ran()
        calls, st = self.drive(gen)
        self.assertTrue(self.gates())
        self.assertIn("src/writer.py", self.gates()[0]["detail"])
        self.assertEqual([p for r, p in calls
                          if r == "evaluator" and "Mode 2" in p], [])
        self.assertEqual(self.ledger()[0]["verdict"], "RETRY")
        self.assertIn("src/writer.py", self.ledger()[0]["reason"])

    def test_a_run_command_that_left_no_log_is_a_retry(self):
        def gen():
            (self.tmp / "src").mkdir(exist_ok=True)
            (self.tmp / "src" / "writer.py").write_text("x")
            self.results({"metrics": {"acc": 0.5}})
        self.drive(gen)
        self.assertTrue(self.gates())
        self.assertIn("no log", self.gates()[0]["detail"])

    def test_an_owned_criterion_reading_red_blocks_pass(self):
        def gen():
            self.complete()
            self.results({"metrics": {"acc": 0.0}})
        _, st = self.drive(gen)
        self.assertTrue(self.gates())
        self.assertIn("owned criterion", self.gates()[0]["detail"])
        self.assertNotEqual(st.get("phase"), "final_eval")

    def test_a_complete_ticket_passes_through_to_the_audit(self):
        _, st = self.drive(self.complete)
        self.assertEqual(self.gates(), [])
        self.assertEqual(st["phase"], "final_eval")

    def test_the_retry_carries_what_is_missing(self):
        n = {"i": 0}

        def gen():
            n["i"] += 1
            if n["i"] == 2:
                self.complete()
            else:
                self.results({"metrics": {"acc": 0.5}})
                self.ran()
        calls, st = self.drive(gen)
        second = [p for r, p in calls if r == "generator"][1]
        self.assertIn("src/writer.py", second)
        self.assertEqual(st["phase"], "final_eval")

    def test_an_abandoned_run_is_retried_unchanged_not_escalated_as_a_no_op(self):
        calls, _ = self.drive(lambda: None)      # writes nothing, 3x
        self.assertEqual(len([r for r, _ in calls if r == "generator"]), 3)
        self.assertEqual([e for e in self.events()
                          if e["event"] == "no_op_session"], [])
        self.assertTrue([e for e in self.events()
                         if e["event"] == "stop_adjudicated"
                         and "retry cap" in e["detail"]])


class TestRetryCapIsAdjudicated(LiveRunCase):
    """journal/from-aibench-retro-20260902.md problem 4: three attempts,
    three real defects each precisely diagnosed, converging -- stopped by
    the counter; attempt 4 passed an hour later on a human's say-so.
    LiveRunCase, because each attempt here WRITES something -- the no-op
    backstop is a different suite."""

    def setUp(self):
        super().setUp()
        loop.wait_approval = lambda st, name, detail: None
        loop.flush_pregate = lambda what: "deadbee"
        self.results({"metrics": {"acc": 0.5}})

    def drive(self, cap_verdict, pass_on=None):
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            gens = len([r for r, _ in calls if r == "generator"])
            if role == "generator":
                (self.tmp / f"attempt{gens}.txt").write_text("x")
            if role == "evaluator":
                if "retry-cap" in prompt:
                    v = cap_verdict
                elif "Mode 1" in prompt:
                    v = {"verdict": "OK"}
                elif pass_on and gens >= pass_on:
                    v = {"verdict": "PASS", "reason": "ok", "evidence": []}
                else:
                    v = {"verdict": "RETRY", "reason": f"defect {gens}",
                         "evidence": []}
                if v is not None:
                    loop.VERDICT.write_text(json.dumps(v))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        return calls, st

    def gens(self, calls):
        return [p for r, p in calls if r == "generator"]

    def test_the_cap_buys_one_adjudication_carrying_the_ledger(self):
        calls, st = self.drive({"verdict": "RETRY", "evidence": [],
                                "reason": "converging: fix the import"},
                               pass_on=4)
        caps = [p for r, p in calls if r == "evaluator" and "retry-cap" in p]
        self.assertEqual(len(caps), 1)
        for needle in ("attempt 1: RETRY -- defect 1",
                       "attempt 3: RETRY -- defect 3"):
            self.assertIn(needle, caps[0])
        self.assertEqual(len(self.gens(calls)), 5,
                         "4 attempts on ticket 1, then ticket 2 once")
        self.assertIn("fix the import", self.gens(calls)[3])
        self.assertIn("attempt 4", self.gens(calls)[3])
        self.assertEqual(st["phase"], "final_eval")
        self.assertTrue([r for r in self.ledger()
                         if r.get("cap_adjudicated")])

    def test_the_extension_is_granted_once(self):
        calls, _ = self.drive({"verdict": "RETRY", "reason": "again",
                               "evidence": []})
        self.assertEqual(len(self.gens(calls)), 4)
        ev = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(ev)
        self.assertIn("defect 4", ev[0]["detail"])

    def test_escalate_from_the_adjudicator_stops_the_loop(self):
        calls, _ = self.drive({"verdict": "ESCALATE", "evidence": [],
                               "reason": "the goal contract is wrong"})
        self.assertEqual(len(self.gens(calls)), 3)
        ev = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("goal contract is wrong", ev[0]["detail"])

    def test_replan_from_the_adjudicator_is_gated_like_any_replan(self):
        calls, st = self.drive({"verdict": "REPLAN", "evidence": [],
                                "reason": "ticket 1 is under-specified"},
                               pass_on=4)
        self.assertEqual(st["replans"], 1)
        self.assertTrue([e for e in self.events() if e["event"] == "replan"])
        self.assertEqual(st["phase"], "final_eval")

    def test_a_junk_adjudication_fails_closed(self):
        calls, _ = self.drive(None)
        self.assertEqual(len(self.gens(calls)), 3)
        ev = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("no usable verdict", ev[0]["detail"])




# ---------- 8.1.17: the 2026-09-18 agentRl retro -----------------------

class TestJournalNesting(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 7c/7d: 22 files
    carried 53 `## Request` sections. The record's header sentence
    names `## Feedback`, and the split landed on it."""

    def state(self):
        return {"phase": "done", "iteration": 1,
                "started": "2026-07-31T10:22:18+00:00",
                "started_epoch": loop.time.time()}

class TestDriverDecidesStall(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 1: five healthy
    trials killed on a Monitor `stall` verdict; the driver was patched
    three times in three days toward one rule -- the driver's clock
    decides, the Monitor only reports."""

    def setUp(self):
        super().setUp()
        # A clock that starts at the real time so mtimes are comparable.
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        self.cfg = self.write_goal(monitor={"interval_min": 1})

    def monitor(self, **verdict):
        loop.claude = lambda *a, **k: json.dumps(verdict)

    def stamp_log(self, age_seconds):
        """Popen wrapper that sets the trial log's mtime relative to the
        REAL clock. The fake clock drifts +600 s per poll, so a fresh
        file is stamped far in the future; an old one far in the past."""
        real_popen = loop.subprocess.Popen

        def popen(*a, **k):
            proc = real_popen(*a, **k)
            t = self._real_time.time() - age_seconds
            os.utime(k["stdout"].name, (t, t))
            return proc
        loop.subprocess = types.SimpleNamespace(
            run=loop.subprocess.run, Popen=popen,
            STDOUT=loop.subprocess.STDOUT)

    def test_a_fresh_log_is_not_a_stall(self):
        body = "**Trial:** sleep 3\n**Monitor Profile:** stall_min: 120"
        st = {"iteration": 1}
        # v8.1.18: 10**9, not 10**7. The fake clock advances 600 s per
        # poll while the real `sleep 3` runs, so on a fast machine the
        # loop spun past a +10**7 s stamp in ~16,700 polls and the
        # driver raised a real stall -- the test depended on CPU speed.
        self.stamp_log(-10 ** 9)                    # written "later"
        self.assertTrue(loop.run_trial("T", body, st, self.cfg))
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("trial_killed", kinds)

    def test_without_stall_min_the_driver_never_kills_on_stall(self):
        body = "**Trial:** sleep 3\n**Monitor Profile:** cuda_oom only"
        self.stamp_log(10 ** 6)                      # silent for days
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.cfg))
        self.assertNotIn("trial_killed",
                         [e["event"] for e in self.events()])

    def test_kill_on_strings_are_read_from_the_profile(self):
        self.assertEqual(loop.kill_signatures(
            "known: x\nkill_on: `CUDA error`, 'Traceback', nan_loss\n"
            "stall_min: 30"), ["CUDA error", "Traceback", "nan_loss"])
        self.assertEqual(loop.kill_signatures("stall_min: 30"), [])

    def test_the_documented_one_line_profile_parses(self):
        """preview.3 live (agy's verified contract blocker): the form
        task-ticket-format.md shows read `X`; `stall_min: 5`;` as the
        kill string, and the last write path kept its "`."."""
        line = ("`kill_on: SWEEP-FATAL`; `stall_min: 5`; "
                "`writes: results/trial.json, results/sweep.json`.")
        self.assertEqual(loop.kill_signatures(line), ["SWEEP-FATAL"])
        self.assertEqual(loop.stall_profile(line),
                         (5, ["results/trial.json", "results/sweep.json"]))

    def test_the_driver_raises_a_stall_the_monitor_missed(self):
        """The trial log stopped 3 h ago, stall_min is 30, the Monitor
        says HEALTHY: the driver kills, and names its own clock."""
        self.monitor(status="HEALTHY")
        body = "**Trial:** sleep 3\n**Monitor Profile:** stall_min: 30"
        st = {"iteration": 2}
        self.stamp_log(3 * 3600)
        self.assertFalse(loop.run_trial("T", body, st, self.cfg))
        killed = [e for e in self.events() if e["event"] == "trial_killed"]
        self.assertTrue(killed and "stall" in killed[0]["detail"])

    def test_declared_writes_paths_count_as_progress(self):
        """A checkpoint written a minute ago is progress even when the
        log itself went quiet (v8d: the log was quiet while the store
        was being written)."""
        self.monitor(status="HEALTHY")
        store = self.tmp / "store" / "ckpt"
        store.mkdir(parents=True)
        ckpt = store / "step-12.pt"
        ckpt.write_text("x")
        t = self._real_time.time() + 10 ** 9        # written "later"
        os.utime(ckpt, (t, t))
        body = ("**Trial:** sleep 3\n**Monitor Profile:**\n"
                "- stall_min: 30\n- writes: store/\n- noise: none")
        self.stamp_log(3 * 3600)                    # the log went quiet
        self.assertTrue(loop.run_trial("T", body, {"iteration": 3},
                                       self.cfg))

    def test_stall_profile_parses_both_keys(self):
        self.assertEqual(loop.stall_profile(
            "poll 10 min; stall_min: 45; writes: `results/`, logs/x.log"),
            (45, ["results/", "logs/x.log"]))
        self.assertEqual(loop.stall_profile("cuda_oom, nan_loss"),
                         (None, []))


class TestReviewRoundsPerLoop(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 5: 16 review
    rounds across 6 replans, ~$150 before a measurement, and never one
    consolidated question to the user."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: ""    # never writes a verdict -> REVISE

    def test_the_cap_counts_across_replans(self):
        cfg = self.write_goal(type="build")
        st = {"review_rounds": loop.MAX_REVIEW_ROUNDS, "replans": 1,
              "review_log": ["replan #0 revision 1: REVISE"]}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(cfg, st)
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(esc and "max_review_rounds" in esc[0]["detail"],
                        esc)
        # v8.1.19: the escalation lists each paid round (B6)
        self.assertIn("replan #0 revision 1: REVISE", esc[0]["detail"])
        self.assertIn("first review, uncounted", esc[0]["detail"])
        self.assertEqual(st["review_rounds"], loop.MAX_REVIEW_ROUNDS,
                         "no re-review was bought at the cap")

    def test_each_paid_review_counts_and_a_reused_one_does_not(self):
        """v8.1.19 (B6): the FIRST review of a plan phase is the replan's
        own cost and is not counted; only re-reviews after a REVISE are.
        DF M0 hit the cap on six first reviews of environment-fact
        replans that disputed nothing in Goal.md."""
        cfg = self.write_goal(type="build")
        st = {}
        with self.assertRaises(SystemExit):     # MAX_REVISIONS exhausted
            loop.phase_contract_review(cfg, st)
        self.assertEqual(st["review_rounds"], loop.MAX_REVISIONS)
        self.assertEqual(len(st["review_log"]), loop.MAX_REVISIONS + 1)

    def test_a_first_review_at_the_cap_is_still_bought(self):
        """Eight environment-fact replans must each get their one review
        even when earlier REVISE rounds used up the cap."""
        cfg = self.write_goal(type="build")
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        st = {"review_rounds": loop.MAX_REVIEW_ROUNDS, "replans": 1}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(cfg, st)
        # (two dispatches: the live session wrote no verdict, B10)
        self.assertEqual(set(calls), {"evaluator"},
                         "the first review, and no Planner revision")

    def test_the_cap_is_a_budget(self):
        cfg = self.write_goal(type="build",
                              budgets={"max_usd": 10, "max_iterations": 8,
                                       "max_review_rounds": 20})
        st = {"review_rounds": 7}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(cfg, st)
        self.assertEqual(st["review_rounds"], 9)      # 2 re-reviews


class TestApiErrorIsADeadSession(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 8: an API 529
    reached the driver as valid JSON with `is_error`, so the 8.1.13
    retry never fired and the replan was charged."""

    def stub(self, *stdouts):
        seen = []
        real = loop.subprocess

        def run(*a, **k):
            out = stdouts[len(seen)]
            seen.append(out)
            return types.SimpleNamespace(stdout=out, returncode=0,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_is_error_json_is_redispatched_once_and_billed(self):
        self.write_goal()
        bad = json.dumps({"type": "result", "subtype": "error_during_execution",
                          "is_error": True, "total_cost_usd": 0.5,
                          "result": "API Error: 529 Overloaded"})
        ok = json.dumps({"total_cost_usd": 2.0, "result": "fine"})
        seen = self.stub(bad, ok)
        st = {"spent_usd": 0.0}
        self.assertEqual(loop.claude(st, "planner", "p"), "fine")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.5)
        self.assertFalse(st["session_died"])
        died = [e for e in self.events() if e["event"] == "session_died"]
        self.assertEqual(len(died), 1)
        self.assertIn("529", died[0]["detail"])


class TestEffortAndRoleClocks(DriverCase):
    """2026-09-18 user request: effort per role, passed as --effort;
    each role's sessions, minutes and spend visible in status and the
    journal; every timestamp in Taipei time."""

    def stub(self, stdout):
        seen = []
        real = loop.subprocess

        def run(cmd, **k):
            seen.append(cmd)
            return types.SimpleNamespace(stdout=stdout, returncode=0,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_effort_is_validated_per_role(self):
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.validate_goal(self.write_goal(
                        effort={"planner": "ultra"}))
                with self.assertRaises(SystemExit):
                    loop.validate_goal(self.write_goal(
                        effort={"driver": "high"}))
            finally:
                sys.stderr = real
        loop.validate_goal(self.write_goal(effort={"planner": "max"}))
        loop.validate_goal(self.write_goal())       # absent = defaults

    def test_effort_reaches_the_cli_and_the_session_event(self):
        self.write_goal(effort={"generator": "xhigh"})
        seen = self.stub(json.dumps({"total_cost_usd": 1.0, "result": "r"}))
        loop.claude({}, "generator", "p")
        cmd = seen[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")
        loop.claude({}, "planner", "p")
        self.assertEqual(seen[1][seen[1].index("--effort") + 1], "high")
        started = [e for e in self.events() if e["event"] == "session"]
        self.assertIn("effort xhigh", started[0]["detail"])

    def test_each_session_is_timed_and_totalled_per_role(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        self.write_goal()
        real = loop.subprocess

        def run(cmd, **k):
            clock.t += 20 * 60                      # a 20-minute session
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 3.0, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        st = {}
        loop.claude(st, "planner", "p")
        loop.claude(st, "planner", "p")
        self.assertEqual(st["roles"]["planner"],
                         {"sessions": 2, "minutes": 40.0, "usd": 6.0})
        self.assertNotIn("session_running", st)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual(len(done), 2)
        self.assertEqual(done[0]["minutes"], 20.0)
        table = "\n".join(loop.role_table(self.write_goal(), st))
        self.assertRegex(table, r"planner\s+claude-opus-5-5\s+high\s+2\s+40m\s+\$6\.00")

    def test_status_shows_the_running_role_and_its_elapsed_time(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        cfg = self.write_goal()
        st = {"phase": "plan", "session_running": {
            "role": "planner", "started_epoch": clock.t - 20 * 60}}
        table = "\n".join(loop.role_table(cfg, st))
        self.assertIn("<- running 20m", table)
        loop.save(loop.STATE, st)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_status(cfg)
        self.assertIn("roles", out.getvalue())
        self.assertIn("<- running 20m", out.getvalue())

    def test_the_journal_carries_the_role_table(self):
        cfg = self.write_goal(type="build")
        st = {"phase": "done", "iteration": 1,
              "started": "2026-07-31T10:22:18+08:00",
              "started_epoch": loop.time.time(),
              "roles": {"evaluator": {"sessions": 3, "minutes": 75.5,
                                      "usd": 2.5}}}
        text = loop.write_journal(cfg, st).read_text()
        self.assertRegex(text, r"evaluator\s+claude-opus-5-5\s+high\s+3\s+1h15m\s+\$2\.50")

    def test_timestamps_are_on_the_project_clock(self):
        """8.3.0: was hard-wired Asia/Taipei; now .claude/cdd.json."""
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"timezone": "Asia/Kolkata"}))
        self.assertTrue(loop.now().endswith("+05:30"), loop.now())
        loop.event("x")
        self.assertTrue(self.events()[-1]["ts"].endswith("+05:30"))

# ---------- v8.1.20: a ticket may defer its own audit (R3) ---------------

class TestAuditDeferredField(DriverCase):
    """STAGES: 19 per-ticket audits of no-code Trial tickets, all PASS,
    nothing found; Evaluator = 40 % of the programme."""

    PLAN_DEFERRED = PLAN.replace(
        "**Boundary:** src/\n",
        "**Boundary:** src/\n**Audit:** deferred\n", 1)

    def drive(self, plan_text, cadence="per-iteration"):
        cfg = self.write_goal(evaluation_cadence=cadence)
        (self.tmp / "Plan.md").write_text(plan_text)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0,
              "criteria_green": ["acc@results/out.json"],   # no first green
              "started_epoch": loop.time.time()}
        loop.phase_iterate(cfg, st)
        return calls

    def test_a_deferred_ticket_buys_no_audit_under_per_iteration(self):
        calls = self.drive(self.PLAN_DEFERRED)
        audits = [p for r, p in calls if r == "evaluator"
                  and "Mode 2" in p and "FINAL" not in p]
        # Step 1 deferred, Step 2 (last ticket) audited as always
        self.assertEqual(len(audits), 1)
        self.assertIn("Phase 1, Step 2", audits[0])
        rows = self.ledger()
        self.assertIn("Audit: deferred", rows[0]["reason"])

    def test_without_the_field_per_iteration_audits_every_ticket(self):
        calls = self.drive(PLAN)
        audits = [p for r, p in calls if r == "evaluator"
                  and "Mode 2" in p and "FINAL" not in p]
        self.assertEqual(len(audits), 2)

    def test_a_first_green_is_audited_even_when_deferred(self):
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(self.PLAN_DEFERRED)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        first = [p for r, p in calls if r == "evaluator" and "Mode 2" in p]
        self.assertTrue(first and "FIRST time" in first[0])


# ---------- v8.1.20: the tree says which framework it really is ----------

class TestTemplateDrift(DriverCase):
    """Four deployments hot-patched the same three defects and none of
    the eleven patches came home."""

    def setUp(self):
        super().setUp()
        (self.tmp / "CLAUDE.md").write_text(
            "# Concept-Driven Development (CDD) 8.1.20\n")
        (self.tmp / "skills").mkdir(exist_ok=True)
        (self.tmp / "skills" / "x.md").write_text("skill\n")
        (self.tmp / ".claude" / "settings.local.json").write_text("{}")

    def test_no_manifest_is_reported_as_such(self):
        self.assertIsNone(loop.template_drift())
        self.assertEqual(loop.framework_label(), "8.1.20 (no manifest)")

    def test_a_pristine_tree_reports_the_release(self):
        loop.write_manifest()
        self.assertEqual(loop.framework_label(), "8.1.20")
        self.assertEqual(loop.template_drift(), ("8.1.20", []))
        files = json.loads(loop.MANIFEST.read_text())["files"]
        self.assertIn("CLAUDE.md", files)
        self.assertIn("skills/x.md", files)
        self.assertNotIn(".claude/settings.json", files)
        self.assertNotIn(".claude/settings.local.json", files)
        self.assertNotIn(".claude/driver/manifest.json", files)

    def test_a_hot_patched_tree_names_the_file(self):
        loop.write_manifest()
        hook = self.tmp / ".claude" / "hooks" / "enforce_authority.py"
        hook.write_text(hook.read_text() + "# local fix\n")
        (self.tmp / "skills" / "x.md").unlink()           # missing too
        version, changed = loop.template_drift()
        self.assertEqual(changed, [".claude/hooks/enforce_authority.py",
                                   "skills/x.md"])
        self.assertEqual(loop.framework_label(),
                         "8.1.20+local(2: enforce_authority.py, x.md)")
        loop.machinery()
        drift = [e for e in self.events() if e["event"] == "template_drift"]
        self.assertEqual(len(drift), 1)
        self.assertIn("format-patch", drift[0]["detail"])

    def test_a_pristine_tree_emits_no_drift_event(self):
        loop.write_manifest()
        loop.machinery()
        self.assertNotIn("template_drift",
                         [e["event"] for e in self.events()])

    def test_the_journal_and_status_carry_the_label(self):
        loop.write_manifest()
        (self.tmp / "Plan.md").write_text(PLAN)
        cfg = self.write_goal()
        text = loop.write_journal(cfg, {
            "phase": "done", "iteration": 1, "replans": 0,
            "spent_usd": 0.0, "started": "2026-10-15T10:00:00+08:00",
            "started_epoch": loop.time.time()}).read_text()
        self.assertIn("- framework: 8.1.20", text)


# ---------- v8.1.19: close keeps the machine records; traces go home (C5) -

class TestTranscriptsGoToThePrimaryTree(unittest.TestCase):
    """EBFT M0-M3b, JEV 1-7, DF M0/M1a: every Tier-2 trace went with its
    worktree."""

    def test_a_worktree_session_archives_into_the_primary_journal(self):
        base = Path(tempfile.mkdtemp(prefix="cdd-tr-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        primary, wt = base / "primary", base / "wt"
        primary.mkdir()
        run = lambda c, cwd: subprocess.run(c, shell=True, cwd=cwd, text=True,
                                            capture_output=True)
        run("git init -q && git -c user.name=t -c user.email=t@t commit -q "
            "--allow-empty -m init && git worktree add -q ../wt -b loop",
            primary)
        self.assertTrue(wt.is_dir(), "worktree fixture")
        transcript = base / "s.jsonl"
        transcript.write_text('{"type":"x"}\n')
        payload = {"cwd": str(wt), "transcript_path": str(transcript),
                   "session_id": "abc"}
        r = subprocess.run([sys.executable,
                            str(HERE.parent / "hooks" / "archive_transcript.py")],
                           input=json.dumps(payload), text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0)
        got = list((primary / "journal" / "traces").glob("*-abc.jsonl"))
        self.assertEqual(len(got), 1, r.stderr)
        self.assertFalse((wt / "journal" / "traces").exists())

    def test_outside_git_it_falls_back_to_cwd(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "archive_transcript",
            HERE.parent / "hooks" / "archive_transcript.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        d = Path(tempfile.mkdtemp(prefix="cdd-nogit-")).resolve()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.assertEqual(mod.primary_tree(d), d)


# ---------- v8.1.19: the Outcome block counts what retros counted (C3, C4)

class TestOutcomeBlockCounts(DriverCase):
    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def state(self):
        return {"phase": "done", "iteration": 3, "replans": 1,
                "spent_usd": 1.0, "gpu_hours": 2.5,
                "review_rounds": 2,
                "review_log": ["replan #0 revision 0: REVISE -- first "
                               "review, uncounted",
                               "replan #0 revision 1: REVISE",
                               "replan #0 revision 2: OK"],
                "started": "2026-10-15T10:00:00+08:00",
                "started_epoch": loop.time.time()}

    def test_c4_review_rounds_gpu_hours_monitor_and_trials(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 20})
        for s in ("HEALTHY", "HEALTHY", "INTERVENE", "HEALTHY"):
            loop.event("monitor", detail=s)
        loop.event("trial_done", detail="Phase 1, Step 1 attempt 1: 83 min "
                                        "wall, exit 0, Deadline 20 min",
                   minutes=83.0, exit=0)
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertIn("- gpu-hours: 2.50 / 20", text)
        self.assertIn("- contract review: 3 round(s) bought, 2 of them "
                      "re-reviews after a REVISE (cap 6)", text)
        self.assertIn("- trial checks: 4 poll(s) · 1 kill(s) on stall or "
                      "kill_on", text)
        self.assertIn("## Trials", text)
        self.assertIn("83 min wall, exit 0, Deadline 20 min", text)
        self.assertIn("## Sign-off", text)

    def test_c4_run_trial_records_its_wall_time(self):
        clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = "**Trial:** sleep 1\n**Monitor Profile:** cuda_oom\n"
        loop.run_trial("Phase 1, Step 1", body, {"iteration": 2}, cfg, 1)
        done = [e for e in self.events() if e["event"] == "trial_done"]
        self.assertEqual(len(done), 1)
        self.assertIn("Phase 1, Step 1 attempt 1:", done[0]["detail"])
        self.assertIn("exit 0", done[0]["detail"])
        self.assertGreater(done[0]["minutes"], 0)


# ---------- v8.1.19: the driver reads Deadline -- to size and to warn -----

class TestDeadlineIsReadNotEnforced(DriverCase):
    """JEVI: a 4x-under Deadline had no effect because nothing read it;
    EBFT M3 polled a 25 h trial 137 times for no decision."""

    BODY = ("**Trial:** sleep 3\n**Monitor Profile:** cuda_oom\n"
            "**Deadline:** 24 × 5.0 min × 1.5 = 180 min "
            "(source: logs/trial-3-1.log)\n")

    def test_the_last_minutes_figure_is_the_deadline(self):
        self.assertEqual(loop.deadline_minutes(self.BODY), 180.0)
        self.assertIsNone(loop.deadline_minutes("**Trial:** x\n"))

    def test_the_poll_interval_grows_with_the_deadline(self):
        cfg = {"monitor": {"interval_min": 10}}
        self.assertEqual(loop.monitor_interval_min(cfg, None), 10)
        self.assertEqual(loop.monitor_interval_min(cfg, 180), 10)
        self.assertEqual(loop.monitor_interval_min(cfg, 1500), 50)
        self.assertEqual(loop.monitor_interval_min({}, 1500), 50)

    def test_overrunning_the_deadline_warns_once_and_never_kills(self):
        clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = clock
        prompts = []

        def monitor(st, role, prompt, *a, **k):
            prompts.append(prompt)
            return json.dumps({"status": "HEALTHY"})
        loop.claude = monitor
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = ("**Trial:** sleep 2\n**Monitor Profile:** cuda_oom\n"
                "**Deadline:** 1 × 2 min × 1.5 = 3 min\n")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1}, cfg))
        warned = [e for e in self.events() if e["event"] == "deadline_exceeded"]
        self.assertEqual(len(warned), 1, "warn once, not every poll")
        self.assertIn("Not a kill", warned[0]["detail"])
        self.assertNotIn("trial_killed", [e["event"] for e in self.events()])

# ---------- v8.1.19: a live Evaluator that wrote no verdict (B10) ---------

class TestMissingVerdictIsRedispatchedOnce(DriverCase):
    """STAGES s8 21:15: an Evaluator exited 0 without verdict.json and
    the absence was read straight as ESCALATE."""

    def test_a_live_session_without_a_verdict_is_asked_again(self):
        self.write_goal()
        calls = []

        def fake(st, role, prompt, *a, **k):
            calls.append(prompt)
            st["session_died"] = False
            if len(calls) == 2:                      # second time: writes
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "forgot"
        loop.claude = fake
        loop.evaluator_verdict({}, "Mode 2 -- evaluation")
        self.assertEqual(len(calls), 2)
        self.assertIn("WITHOUT writing verdict.json", calls[1])
        self.assertTrue(loop.VERDICT.exists())
        self.assertIn("verdict_missing", [e["event"] for e in self.events()])

    def test_a_dead_session_is_not_asked_a_third_time(self):
        self.write_goal()
        calls = []

        def dead(st, role, prompt, *a, **k):
            calls.append(role)
            st["session_died"] = True
            return ""
        loop.claude = dead
        loop.evaluator_verdict({}, "Mode 2 -- evaluation")
        self.assertEqual(calls, ["evaluator"])
        self.assertNotIn("verdict_missing",
                         [e["event"] for e in self.events()])

    def test_a_verdict_on_the_first_try_is_not_re_asked(self):
        self.write_goal()
        calls = []

        def fake(st, role, prompt, *a, **k):
            calls.append(role)
            loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return "ok"
        loop.claude = fake
        loop.evaluator_verdict({}, "Mode 1 -- contract review")
        self.assertEqual(calls, ["evaluator"])


# ---------- v8.1.19: a trial that fails twice identically is adjudicated --

class TestTrialFailingTwiceIsAdjudicated(DriverCase):
    """JEV loop 3: a vLLM OOM was relaunched verbatim (Protocol #5 is for
    nondeterministic deaths) and bought nothing."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, loop, "run_trial", loop.run_trial)
        self.cfg = self.write_goal(type="experiment")
        (self.tmp / "Plan.md").write_text(
            PLAN.replace("**Boundary:** src/\n",
                         "**Boundary:** src/\n**Trial:** false\n", 1))
        loop.git_commit = lambda msg: "abc1234"
        loop.run_trial = lambda *a, **k: False       # every launch dies

    def drive(self, adjudication):
        prompts = []

        def fake(st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator" and "trial-failure adjudication" in prompt:
                loop.VERDICT.write_text(json.dumps(adjudication))
            elif role == "evaluator" and "contract review" in prompt:
                loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return "STATUS: pass"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.cfg, st)
        return st, prompts

    def test_the_second_identical_death_goes_to_adjudication(self):
        st, prompts = self.drive({"verdict": "ESCALATE",
                                  "reason": "the Trial line OOMs by design"})
        adj = [p for r, p in prompts if "trial-failure adjudication" in p]
        self.assertEqual(len(adj), 1)
        self.assertIn("2 consecutive attempts", adj[0])
        verdicts = [r["verdict"] for r in self.ledger()]
        self.assertEqual(verdicts, ["RETRY", "ESCALATE"],
                         "one relaunch, then the adjudicator decides")
        ev = [e for e in self.events() if e["event"] == "stop_adjudicated"]
        self.assertTrue(ev and "(trial)" in ev[0]["detail"])

    def test_an_adjudicated_replan_takes_the_replan_route(self):
        loop.wait_approval = lambda st, name, detail: None
        loop.flush_pregate = lambda what: ""
        launches = []                       # two deaths, then it runs
        loop.run_trial = lambda *a, **k: (launches.append(1) or
                                          len(launches) > 2)
        st, prompts = self.drive({"verdict": "REPLAN",
                                  "reason": "the config needs a smaller "
                                            "batch; a fresh plan fixes it"})
        kinds = [e["event"] for e in self.events()]
        self.assertIn("replan", kinds)
        self.assertEqual(st["replans"], 1)
        self.assertEqual([r["verdict"] for r in self.ledger()][:2],
                         ["RETRY", "REPLAN"])


# ---------- v8.1.19: `pause-after` -- stop at a ticket boundary (B9) ------

class TestPauseAfter(DriverCase):
    """STAGES s6, s9, s18: three loops needed "stop after ticket N"; the
    workaround once deleted the checkpoints the user wanted."""

    def run_cmd(self, *args):
        argv, sys.argv = sys.argv, ["loop.py", *args]
        self.addCleanup(setattr, sys, "argv", argv)
        class Buf(io.StringIO):          # main() reconfigures stdout
            def reconfigure(self, **k):
                pass
        buf = Buf()
        real, sys.stdout = sys.stdout, buf
        try:
            loop.main()
        finally:
            sys.stdout = real
        return buf.getvalue()

    def test_the_command_records_the_flag_and_validates_the_ticket(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.STATE.write_text(json.dumps({"phase": "iterate"}))
        out = self.run_cmd("pause-after", "Phase 1, Step 1")
        self.assertIn("will pause after Phase 1, Step 1", out)
        # 8.1.21: a flag file, not a state key (see pause_requested())
        self.assertEqual(loop.pause_requested(), "Phase 1, Step 1")
        self.assertNotIn("pause_after", json.loads(loop.STATE.read_text()))
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    self.run_cmd("pause-after", "Phase 9, Step 9")
            finally:
                sys.stderr = real

    def test_the_driver_pauses_after_that_ticket_passes(self):
        cfg = self.write_goal(evaluation_cadence="final-pass")
        (self.tmp / "Plan.md").write_text(PLAN)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started_epoch": loop.time.time(),
              "pause_after": "Phase 1, Step 1"}
        loop.phase_iterate(cfg, st)
        kinds = [e["event"] for e in self.events()]
        self.assertIn("paused", kinds)
        self.assertEqual(st["phase"], "iterate", "resumable")
        self.assertNotIn("pause_after", st, "consumed on firing")
        self.assertEqual(calls.count("generator"), 1,
                         "Step 2 was not dispatched")
        todo = [i for i, *_r, d in loop.tickets(
            (self.tmp / "Plan.md").read_text()) if not d]
        self.assertEqual(todo, ["Phase 1, Step 2"])

    def test_without_the_flag_the_loop_runs_on(self):
        cfg = self.write_goal(evaluation_cadence="final-pass")
        (self.tmp / "Plan.md").write_text(PLAN)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        self.assertEqual(calls.count("generator"), 2)
        self.assertNotIn("paused", [e["event"] for e in self.events()])


# ---------- v8.1.19: first-start preflight checks (B8) --------------------

class TestFirstStartPreflight(DriverCase):
    """STAGES: ten loops whose "<dir> absent" preflight went false by
    design after ticket 1, so ~16 restarts each needed a hand-edit."""

    CHECKS = [{"name": "env ok", "run": "true"},
              {"name": "results absent", "run": "false",
               "when": "first-start"}]

    def test_a_first_start_runs_every_check(self):
        cfg = self.write_goal(preflight=self.CHECKS)
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.preflight(cfg, resume=False)
            finally:
                sys.stderr = real

    def test_a_resume_skips_first_start_checks_and_says_so(self):
        cfg = self.write_goal(preflight=self.CHECKS)
        loop.preflight(cfg, resume=True)             # does not die
        ev = [e for e in self.events() if e["event"] == "preflight_skipped"]
        self.assertEqual(len(ev), 1)
        self.assertIn("results absent", ev[0]["detail"])
        ran = [e["detail"] for e in self.events()
               if e["event"] == "preflight"]
        self.assertEqual(ran, ["ok   env ok"])

    def test_an_always_check_still_fails_a_resume(self):
        cfg = self.write_goal(preflight=[
            {"name": "endpoint", "run": "false"}])
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.preflight(cfg, resume=True)
            finally:
                sys.stderr = real

    def test_when_is_validated(self):
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.validate_goal(self.write_goal(preflight=[
                        {"name": "x", "run": "true", "when": "sometimes"}]))
            finally:
                sys.stderr = real
        loop.validate_goal(self.write_goal(preflight=self.CHECKS))


# ---------- v8.1.19: criteria re-read when a gate clears (B7) -------------

class TestCriteriaReloadAtTheGate(DriverCase):
    """STAGES: seven gate-time goal.json amendments, six restarts to load
    them, one loop that did not restart and paid three retries."""

    def test_an_amendment_is_loaded_and_recorded(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[
            {"metric": "acc", "op": ">", "value": 0.5,
             "source": "results/out.json", "probe": "smoke: 0.61"},
            {"metric": "n", "op": ">=", "value": 10,
             "source": "results/out.json", "probe": "smoke: n = 40"}])
        loop.reload_criteria(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.5)
        self.assertEqual(len(cfg["criteria"]), 2)
        ev = [e for e in self.events() if e["event"] == "criteria_amended"]
        self.assertEqual(len(ev), 1)
        self.assertIn("~ acc@results/out.json: > 0.0 -> > 0.5",
                      ev[0]["detail"])
        self.assertIn("+ n@results/out.json >= 10", ev[0]["detail"])

    def test_an_unchanged_file_is_silent(self):
        cfg = self.write_goal()
        loop.reload_criteria(cfg)
        self.assertEqual(self.events(), [])

    def test_a_malformed_amendment_is_refused_and_the_old_stand(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": "~", "value": 1}])
        loop.reload_criteria(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.0)
        kinds = [e["event"] for e in self.events()]
        self.assertIn("criteria_amendment_refused", kinds)
        self.assertNotIn("criteria_amended", kinds)

    def test_budgets_reload_still_leaves_criteria_frozen(self):
        """Protocol #4 between gates: reload_budgets() must not become
        the back door."""
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": ">",
                                   "value": 0.9,
                                   "source": "results/out.json"}])
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.0)


# ---------- v8.1.19: a connectivity death is a wait, not an attempt (B3) -

class TestNetworkWaitIsNotAnAttempt(DriverCase):
    """NVFP4 L2/L5 and DF M0: a 37-minute DNS outage = three burned
    attempts, a dead adjudicator and an escalation."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock(start=1_000_000.0, step=60.0)
        loop.time = self.clock
        self.addCleanup(setattr, loop, "network_up", loop.network_up)
        self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                 "max_network_wait_min": 3})

    def stub_runs(self, outcomes):
        """Each outcome: 'net' (connectivity error), 'junk' (unparseable),
        or 'ok'. Consumed in order; the last one repeats."""
        real = loop.subprocess
        seen = []

        def run(cmd, **k):
            o = outcomes[min(len(seen), len(outcomes) - 1)]
            seen.append(o)
            if o == "net":
                return types.SimpleNamespace(stdout=json.dumps({
                    "is_error": True, "subtype": "error_api",
                    "result": "API Error: getaddrinfo EAI_AGAIN "
                              "api.anthropic.com", "total_cost_usd": 0}),
                    returncode=0, stderr="")
            if o == "junk":
                return types.SimpleNamespace(stdout="not json",
                                             returncode=1, stderr="boom")
            return types.SimpleNamespace(stdout=json.dumps(
                {"total_cost_usd": 0.5, "result": "done"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_an_outage_that_ends_is_waited_out_and_redispatched(self):
        seen = self.stub_runs(["net", "net", "ok"])
        probes = iter([False, False, True])
        loop.network_up = lambda: next(probes, True)
        st = {"run_epoch": self.clock.time(), "run_hours": 0.0}
        self.assertEqual(loop.claude(st, "generator", "p"), "done")
        self.assertFalse(st["session_died"])
        self.assertEqual(seen, ["net", "net", "ok"])
        kinds = [e["event"] for e in self.events()]
        self.assertIn("network_wait", kinds)
        self.assertIn("network_restored", kinds)
        self.assertNotIn("network_wait_exhausted", kinds)
        self.assertTrue(st.get("run_epoch"), "the clock restarted")

    def test_the_wait_does_not_meter_driver_runtime(self):
        self.stub_runs(["net", "net", "ok"])
        probes = iter([False, False, False, True])
        loop.network_up = lambda: next(probes, True)
        st = {"run_epoch": self.clock.time(), "run_hours": 0.0}
        loop.claude(st, "generator", "p")
        # 4 probe sleeps of 60 s happened; none of them is runtime
        self.assertLess(loop.wall_hours(st), 4 * 60 / 3600)

    def test_an_outage_that_outlasts_the_cap_is_a_dead_session(self):
        seen = self.stub_runs(["net"])
        loop.network_up = lambda: False
        st = {}
        loop.claude(st, "generator", "p")
        self.assertTrue(st["session_died"])
        self.assertIn("not restored within 3 min", st["session_died_why"])
        kinds = [e["event"] for e in self.events()]
        self.assertIn("network_wait_exhausted", kinds)
        self.assertEqual(seen.count("net"), 2, "no re-dispatch storm")

    def test_a_non_connectivity_death_does_not_wait(self):
        self.stub_runs(["junk"])
        loop.network_up = lambda: (_ for _ in ()).throw(
            AssertionError("probed the network for a non-network death"))
        st = {}
        loop.claude(st, "evaluator", "p")
        self.assertTrue(st["session_died"])
        self.assertNotIn("network_wait",
                         [e["event"] for e in self.events()])

    def test_a_dead_generator_is_not_an_attempt_in_the_iteration(self):
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "abc1234"

        def dead(st, role, prompt, *a, **k):
            st["session_died"] = True
            st["session_died_why"] = "connectivity not restored"
            return ""
        loop.claude = dead
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        rows = self.ledger()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("session_died"))
        self.assertEqual(rows[0]["attempt"], 0, "not an attempt")
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("output_gate", kinds)
        self.assertNotIn("retry", kinds)
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(esc and "infrastructure" in esc[0]["detail"])


# ---------- v8.1.18: the record keeps what a retro needs (C1, C2, C8) ----

class TestJournalKeepsWhatARetroNeeds(DriverCase):
    """journal/retro-20261015-cross-project.md, section 2C."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def state(self):
        return {"phase": "done", "iteration": 3, "replans": 1,
                "spent_usd": 1.0, "started": "2026-10-15T10:00:00+08:00",
                "started_epoch": loop.time.time()}

    def test_c1_a_long_gate_wait_is_in_the_record(self):
        cfg = self.write_goal()
        loop.event("approval_waiting", gate="plan",
                   detail="plan gate open 4.0h; approve when ready")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertIn("**approval_waiting**", text)

    def test_c2_a_streak_of_dead_sessions_is_one_line(self):
        cfg = self.write_goal()
        for _ in range(5):
            loop.event("session_died", detail="generator: EAI_AGAIN")
        loop.event("escalate", detail="no usable verdict")
        loop.event("session_died", detail="evaluator: 529")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertEqual(text.count("**session_died**"), 2)
        self.assertIn("×5 **session_died** — generator: EAI_AGAIN", text)
        self.assertIn("**escalate** — no usable verdict", text)
        # order is kept: the streak is flushed before the escalation
        self.assertLess(text.index("×5"), text.index("**escalate**"))

    def test_c2_a_replan_reason_is_not_cut_mid_sentence(self):
        cfg = self.write_goal()
        reason = "plan defect: " + "the Spec contradicts Goal.md " * 12
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 2, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "REPLAN", "reason": reason,
             "evidence": [], "criteria": []}) + "\n")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertGreater(len(reason), 120)
        self.assertIn(reason, text)

    def test_c8_hook_denials_event_quotes_the_denial(self):
        self.write_goal()
        log = self.tmp / "logs" / "denials.log"
        real = loop.subprocess

        def run(cmd, **k):
            with log.open("a") as fh:          # the hook, mid-session
                fh.write("2026-10-15T10:01:00+08:00\tgenerator\t"
                         "Core files are read-only to the Generator.\t"
                         "Bash: echo x > Plan.md\tnet=target "
                         "token=plan.md\tfull=-\n")
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.1, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        loop.claude({}, "generator", "p")
        den = [e for e in self.events() if e["event"] == "hook_denials"]
        self.assertEqual(len(den), 1)
        self.assertIn("1 authority denial", den[0]["detail"])
        self.assertIn("Core files are read-only", den[0]["detail"])
        self.assertIn("echo x > Plan.md", den[0]["detail"])
        self.assertIn("net=target token=plan.md", den[0]["detail"])


# ---------- v8.1.18: a user replan flushes the ticket's work first (B5) --

# ---------- v8.1.18: a cap raised mid-trial applies to that trial (B4) ---

class TestBudgetReloadInsideTrial(DriverCase):
    """JEV loop 5: `status` read 12.2 / 20 GPU-h while run_trial killed
    the third seed against the 12.0 cap captured at dispatch."""

    def test_a_raised_gpu_cap_is_read_while_the_trial_runs(self):
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        # the FILE carries the raised cap ...
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 1_000_000})
        # ... the dispatch-time dict still carries the old, tiny one
        cfg["budgets"]["max_gpu_hours"] = 0.01
        body = "**Trial:** sleep 1\n**Monitor Profile:** cuda_oom"
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1}, cfg))
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("escalate", kinds)
        self.assertEqual(cfg["budgets"]["max_gpu_hours"], 1_000_000)

    def test_without_a_raise_the_cap_still_trips_during_the_trial(self):
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 0.01})
        body = "**Trial:** sleep 1\n**Monitor Profile:** cuda_oom"
        self.assertFalse(loop.run_trial("T", body, {"iteration": 1}, cfg))
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(esc and "budget" in esc[0]["detail"])


# ---------- v8.1.18: the prompt travels on stdin (B2) --------------------

class TestPromptOnStdin(DriverCase):
    """A 128 KB+ replan prompt on argv hit E2BIG and crashed the driver
    after the replan counter was incremented, in three deployments."""

    def test_prompt_is_passed_as_input_not_as_an_argument(self):
        seen = []
        real = loop.subprocess

        def run(cmd, **k):
            seen.append((cmd, k))
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.1, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        self.write_goal()
        big = "ledger " * 40_000                      # ~280 KB
        loop.claude({}, "planner", big)
        cmd, kwargs = seen[0]
        self.assertEqual(kwargs.get("input"), big)
        self.assertNotIn(big, cmd)
        self.assertEqual(cmd[:2], ["claude", "-p"])
        self.assertTrue(all(len(a) < 128_000 for a in cmd),
                        "no argv element may approach the E2BIG limit")


# ---------- v8.1.18: five hook false positives from seven deployments ---

class TestHookFalsePositives20261015(HookCaller, unittest.TestCase):
    """journal/retro-20261015-cross-project.md section 2A. Each case is
    the real command a deployment was denied on, beside the real denial
    the fix must not loosen."""

    def test_a1_trailing_slash_boundary_covers_the_directory_itself(self):
        # EBFT M5b: `rm -rf runs/x` against Boundary `runs/x/` -> stop.
        self.assertEqual(self.call("generator", "Bash",
                                   {"command": "rm -rf runs/x"},
                                   boundary="runs/x/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash",
                                   {"command": "rm -rf runs/xy"},
                                   boundary="runs/x/"), self.LOGGED)

    def test_a2a_merge_base_is_not_a_merge(self):
        # EBFT M3, NVFP4 L9, DF 10-10: killed the final audit each time.
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge-base HEAD origin/master"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge-tree A B"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge feature"}), self.DENY)

    def test_a2b_git_writes_in_a_tmp_scratch_tree_are_scratch(self):
        # EBFT M5c, DF 10-10: the Evaluator's /tmp reconstruction and a
        # Planner probing a pinned revision, both denied driver-only.
        for cmd in ("cd /tmp/x && git init -q && git add . && "
                    "git commit -q -m snapshot",
                    "git -C /tmp/seta checkout abc123",
                    "D=/tmp/x; git -C $D add ."):
            self.assertEqual(self.call("evaluator", "Bash",
                                       {"command": cmd}), self.ALLOW, cmd)

    def test_a2b_push_and_unresolved_trees_stay_denied(self):
        for cmd in ("git -C /tmp/seta push",
                    "cd /tmp && git push",
                    "cd /tmp && cd - && git add .",      # cd not followed
                    'cd "/tmp/x" && git add .',          # quoted: data
                    'git -C "$D" add .',                 # unresolved $
                    "git commit -m x",
                    "git log --oneline\ngit add -A"):
            self.assertEqual(self.call("planner", "Bash",
                                       {"command": cmd}), self.DENY, cmd)

    def test_a3_shell_grouping_is_not_a_write_target(self):
        # DF 10-10 11:11: the ticket format's Run Command in a subshell.
        self.assertEqual(self.call("generator", "Bash", {
            "command": "( { python3 run.py; pytest -q; } 2>&1 | "
                       "tee logs/latest.log ) | tail -40"},
            boundary="src/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "{ echo x > src/a.py; }"}, boundary="src/"),
            self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "( pytest 2>&1 | tee Plan.md )"}, boundary="src/"),
            self.DENY)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "{ echo x > Architecture.md; }"}, boundary="src/"),
            self.DENY)

    def test_a4_a_multiline_sed_script_is_not_the_target(self):
        # JEV loop 6: GNU sed append, read as a write to `1a/`.
        cmd = "sed -i '1a\\\nimport os' src/x.py"
        self.assertEqual(self.call("generator", "Bash", {"command": cmd},
                                   boundary="src/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "sed -i '1a\\\nimport os' Plan.md"},
            boundary="src/"), self.DENY)

    def test_a5_a_denial_names_its_net_and_keeps_the_whole_command(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "src/", "CLAUDE_PROJECT_DIR": d}
            long_cmd = "echo x > Architecture.md  # " + "y" * 400
            for cmd in (long_cmd, "git commit -m x"):
                subprocess.run([sys.executable, str(HOOK)], env=env,
                               text=True, capture_output=True,
                               input=json.dumps({"tool_name": "Bash",
                                                 "tool_input": {
                                                     "command": cmd}}))
            lines = (Path(d) / "logs" / "denials.log").read_text() \
                .splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("net=target token=architecture.md", lines[0])
            self.assertIn("net=git token=commit", lines[1])
            self.assertIn("full=-", lines[1])          # short: inline
            full = lines[0].split("full=")[1].strip()
            self.assertNotEqual(full, "-")
            self.assertEqual((Path(d) / full).read_text(),
                             "Bash: " + long_cmd)
            # the driver counts records by their leading timestamp
            self.assertTrue(all(ln[:4].isdigit() for ln in lines))


# ---------- 8.1.21: the opd-pipe retro batch -----------------------------

class TestPauseAfterSurvivesTheDriversSaves(DriverCase):
    run_cmd = TestPauseAfter.run_cmd
    """opd-pipe e007-l2b: `pause-after` was issued while the driver sat
    at the plan gate; the driver's next save(STATE, st) overwrote the
    key and it ran through Phase 2, Step 2."""

    def test_a_running_drivers_save_does_not_erase_the_request(self):
        cfg = self.write_goal(evaluation_cadence="final-pass")
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.STATE.write_text(json.dumps({"phase": "gate"}))
        self.run_cmd("pause-after", "Phase 1, Step 1")
        # the driver, holding its own copy, saves without the key
        st = self.iterate_state()
        loop.save(loop.STATE, st)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        loop.phase_iterate(cfg, st)
        self.assertIn("paused", [e["event"] for e in self.events()])
        self.assertEqual(calls.count("generator"), 1)
        self.assertEqual(loop.pause_requested(), "", "consumed on firing")

class TestGpuHoursCountGpus(DriverCase):
    """opd-pipe e007-l1b: 5.1 h wall on two GPUs was billed 5.1 GPU-h."""

    def test_the_field_is_parsed_and_defaults_to_one(self):
        self.assertEqual(loop.gpu_count("**GPUs:** 4\n**Trial:** x"), 4)
        self.assertEqual(loop.gpu_count("**GPUs:** 2 (A100)\n"), 2)
        self.assertEqual(loop.gpu_count("**Trial:** x"), 1)
        self.assertEqual(loop.gpu_count("**GPUs:** 0"), 0)   # preview.2: CPU-only

    def test_the_bill_is_wall_hours_times_gpus(self):
        clock = FakeClock(step=1800.0)          # 30 min per poll
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.2\n**GPUs:** 3\n**Monitor Profile:** none"
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        loop.run_trial("T", body, st, cfg)
        self.assertGreater(st["gpu_hours"], 0.0)
        # every poll is 0.5 wall-hours; billed x3 -> a multiple of 1.5
        self.assertAlmostEqual(st["gpu_hours"] / 1.5,
                               round(st["gpu_hours"] / 1.5), places=6)


class TestOverviewCap(DriverCase):
    """opd-pipe problem 4: the Overview grew 39 -> 1,657 lines and the
    Generators sampled read none of it."""

    def arch(self, n):
        body = "\n".join(f"- line {i}" for i in range(n))
        (self.tmp / "Architecture.md").write_text(
            f"# Architecture\n\n## Overview\n{body}\n\n## API Surface\n"
            + "\n".join("- api" for _ in range(200)) + "\n")

    def test_counts_only_the_overview(self):
        self.arch(12)
        self.assertEqual(loop.overview_lines(
            (self.tmp / "Architecture.md").read_text()), 12)
        self.assertEqual(loop.overview_lines("# A\n\n## Data\nx\n"), 0)

    def test_an_oversized_overview_is_a_plan_problem(self):
        cfg = self.write_goal()
        self.arch(loop.OVERVIEW_MAX_LINES + 1)
        probs = loop.plan_problems(cfg, PLAN)
        self.assertTrue(any("Overview" in p for p in probs), probs)
        self.arch(loop.OVERVIEW_MAX_LINES)
        self.assertEqual(loop.plan_problems(cfg, PLAN), [])


CARRY_PLAN = """# Plan

### Phase 1, Step 1: First ticket
**Boundary:** src/

### Phase 1, Step 2: Second ticket
**Boundary:** src/other/

### Phase 1, Step 3: Third ticket
**Boundary:** src/third/
"""


class TestCarry(DriverCase):
    """opd-pipe problem 2: 28 Non-blocking lines, three of which came
    true later because nothing handed them to the next session."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(CARRY_PLAN)
        loop.git_commit = lambda msg: "deadbee"

    def test_a_carry_line_reaches_later_generators_and_the_final_audit(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        prompts = []

        def fake(_st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator":
                v = {"verdict": "PASS", "reason": "ok", "evidence": []}
                if "'Phase 1, Step 1'" in prompt:
                    v["carry"] = ["reference forward keeps gradients; "
                                  "peak memory will show it"]
                loop.VERDICT.write_text(json.dumps(v))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        loop.phase_final(cfg, st)
        gens = [p for r, p in prompts if r == "generator"]
        self.assertNotIn("Carried findings", gens[0])
        self.assertIn("keeps gradients", gens[1])
        self.assertIn("keeps gradients", gens[2])
        final = [p for r, p in prompts if "FINAL evaluation" in p]
        self.assertTrue(final and "keeps gradients" in final[0])
        self.assertIn("resolved / does not apply", final[0])
        self.assertEqual(st["carry"][0]["from"], "Phase 1, Step 1")
        self.assertIn("carry", [e["event"] for e in self.events()])

    def test_the_list_is_bounded(self):
        st = {}
        for i in range(3):
            loop.absorb_carry(st, {"carry": [f"c{i}-{j}" for j in range(15)]},
                              f"t{i}")
        self.assertEqual(len(st["carry"]), loop.CARRY_MAX)
        self.assertEqual(st["carry"][-1]["line"], "c2-14")
        loop.absorb_carry(st, {"carry": []}, "none")
        loop.absorb_carry(st, {}, "none")
        self.assertEqual(loop.carry_text({}), "")


TDD_PLAN = """# Plan

### Phase 1, Step 1: Writer with tests
**Output:** src/writer.py
**Test Contract:**
- test_writes: input -> writes results/out.json
**Boundary:** src/, results/out.json
**Run Command:** python3 src/writer.py 2>&1 | tee logs/latest.log
"""


class TestRedLogGate(DriverCase):
    """opd-pipe problem 10: 78 of 93 code tickets wrote the code first."""
    drive, ran = TestOutputGate.drive, TestOutputGate.ran
    complete, gates = TestOutputGate.complete, TestOutputGate.gates

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(TDD_PLAN)
        loop.git_commit = lambda msg: "deadbee"

    def test_a_ticket_with_a_test_contract_needs_its_red_run_on_disk(self):
        self.drive(self.complete)
        self.assertTrue(self.gates())
        self.assertIn("red run", self.gates()[0]["detail"])
        self.assertIn("tdd-red-1.log", self.gates()[0]["detail"])

    def test_the_red_log_satisfies_it(self):
        def gen():
            self.complete()
            (self.tmp / "logs" / "tdd-red-1.log").write_text(
                "FAILED test_writes - ModuleNotFoundError")
        calls, st = self.drive(gen)
        self.assertEqual(self.gates(), [])
        self.assertEqual(self.ledger()[0]["verdict"], "PASS")

    def test_the_generator_is_told_where(self):
        calls, _ = self.drive(self.complete)
        gen = [p for r, p in calls if r == "generator"][0]
        self.assertIn("Red log: logs/tdd-red-1.log", gen)

    def test_no_test_contract_means_no_red_log_required(self):
        (self.tmp / "Plan.md").write_text(OUTPUT_PLAN)
        self.drive(self.complete)
        self.assertEqual(self.gates(), [])


class TestAutoDeferredTrialAudit(DriverCase):
    """opd-pipe problem 6: `Audit: deferred` was written once in 20
    loops; the driver can see a no-code Trial re-run itself."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, loop, "run_trial", loop.run_trial)
        self.addCleanup(setattr, loop, "tree_fingerprint",
                        loop.tree_fingerprint)
        self.cfg = self.write_goal(type="experiment")
        (self.tmp / "Plan.md").write_text(
            CARRY_PLAN.replace("**Boundary:** src/\n",
                               "**Boundary:** src/\n**Trial:** true\n", 1)
            .replace("**Boundary:** src/other/\n",
                     "**Boundary:** src/other/\n**Trial:** true\n", 1)
            .replace("**Boundary:** src/third/\n",
                     "**Boundary:** src/third/\n**Trial:** true\n", 1))
        loop.git_commit = lambda msg: "abc1234"
        loop.run_trial = lambda *a, **k: True
        loop.tree_fingerprint = lambda: "same"          # no code change
        self.results({"metrics": {"acc": 0.5}})

    def drive(self, st):
        prompts = []

        def fake(_st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": []}))
            return "STATUS: pass"
        loop.claude = fake
        loop.phase_iterate(self.cfg, st)
        return [p for r, p in prompts if r == "evaluator" and "Mode 2" in p]

    def test_a_no_code_trial_rerun_is_deferred_but_first_green_is_not(self):
        st = self.iterate_state()
        audits = self.drive(st)
        # Step 1: acc goes green for the first time -> audited.
        # Step 2: same harness, nothing changed, not first green -> free.
        # Step 3: the last ticket is never deferred (the final pass follows).
        self.assertEqual(len(audits), 2)
        self.assertIn("'Phase 1, Step 1'", audits[0])
        self.assertIn("'Phase 1, Step 3'", audits[1])
        self.assertIn("no code change", self.ledger()[1]["reason"])

    def test_a_trial_ticket_that_changed_code_is_still_audited(self):
        fp = iter("abcdefghij")
        loop.tree_fingerprint = lambda: next(fp)
        st = self.iterate_state()
        self.assertEqual(len(self.drive(st)), 3)


class TestEvaluatorAuditTier(DriverCase):
    """8.2.1: `models.evaluator_audit` buys the routine per-ticket audit
    from a cheaper model; first green, final, contract review and
    adjudication stay on `models.evaluator` (opd-pipe problem 6: the
    Evaluator was 53 % of spend with the GPU idle throughout)."""

    VALID = TestValidateGoal.VALID

    def test_session_choice_falls_back_to_the_role(self):
        cfg = {"models": dict(loop.DEFAULT_MODELS)}
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator", "claude-opus-5-5", "high"))
        cfg["models"]["evaluator_audit"] = "claude-sonnet-5-5"
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator_audit", "claude-sonnet-5-5", "high"))
        cfg["effort"] = {"evaluator_audit": "medium"}
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit")[2],
                         "medium")
        self.assertEqual(loop.session_choice(cfg, "evaluator")[0],
                         "evaluator")

    def test_validate_accepts_a_full_id_and_refuses_an_alias(self):
        ok = dict(self.VALID, models=dict(self.VALID["models"],
                                          evaluator_audit="claude-sonnet-5"),
                  effort={"evaluator_audit": "medium"})
        loop.validate_goal(ok)
        bad = dict(self.VALID, models=dict(self.VALID["models"],
                                           evaluator_audit="sonnet"))
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.validate_goal(bad)
            finally:
                sys.stderr = real

    def test_only_the_routine_audit_uses_the_tier(self):
        cfg = self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                          evaluator_audit="claude-sonnet-5-5"))
        (self.tmp / "Plan.md").write_text(CARRY_PLAN)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})
        seen = []

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                seen.append((prompt[:40], k.get("tier", "")))
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": []}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        loop.phase_final(cfg, st)
        tiers = [t for _p, t in seen]
        # ticket 1: first green -> full evaluator; 2 and 3: audit tier;
        # final: full evaluator
        self.assertEqual(tiers, ["", "audit", "audit", ""])

    def test_status_shows_the_tier_row_once_it_has_spent(self):
        cfg = self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                          evaluator_audit="claude-sonnet-5-5"))
        st = {"roles": {"evaluator_audit": {"sessions": 3, "minutes": 12.0,
                                             "usd": 1.5}}}
        text = "\n".join(loop.role_table(cfg, st, live=False))
        self.assertIn("evaluator_audit ", text,
                      "the role column must be wide enough for the tier")
        self.assertIn("claude-sonnet-5-5", text)


class TestHookCommentsAreData(HookCaller, unittest.TestCase):
    """8.2.1 toy run, 17:19:08: a read-only Evaluator's `cp ... /tmp/x/
    # restore clean copy` was denied as a shell write to 'copy'."""

    def test_the_live_false_positive(self):
        self.assertEqual(self.call("evaluator", "Bash", {"command":
            "cd /repo\ncp -r src tests scripts /tmp/eval_sandbox/   "
            "# restore clean copy\ncd /tmp/eval_sandbox\npython3 x.py"}),
            self.ALLOW)

    def test_a_comment_naming_git_or_rm_is_not_a_command(self):
        self.assertEqual(self.call("generator", "Bash", {"command":
            "# git commit happens in the driver\npytest -q"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {"command":
            "ls results  # do not rm goal.json here"}), self.ALLOW)

    def test_a_quoted_hash_is_not_a_comment(self):
        # the write after the quoted '#' is still a write to a core file
        self.assertEqual(self.call("generator", "Bash", {"command":
            "echo '# heading' > Architecture.md"}), self.DENY)

    def test_a_real_write_before_the_comment_is_still_decided(self):
        self.assertEqual(self.call("generator", "Bash", {"command":
            "cp a.txt Plan.md  # harmless"}), self.DENY)
        self.assertEqual(self.call("generator", "Bash", {"command":
            'git commit -m "x"  # note'}), self.DENY)

    def test_strip_comments_unit(self):
        sys.path.insert(0, str(HOOK.parent))
        import enforce_authority as ea
        self.assertEqual(ea.strip_comments("a # b\nc"), "a \nc")
        self.assertEqual(ea.strip_comments("echo '#x' > f"), "echo '#x' > f")
        self.assertEqual(ea.strip_comments("x#y"), "x#y")


# ---------- 8.2.2: the driver correctness batch ------------------------
#
# Every case here was probed against 8.2.1 before it was fixed
# (journal/proposals-20261029/evaluation-20261029.md, sections 4.1-4.3;
# journal/from-taujudgeexp-retro-20261110.md).

class TestCriteriaAreFiniteNumbers(DriverCase):
    """check_criteria() called itself fail-closed and passed four inputs
    that are not a met threshold."""

    def crit(self, payload, **c):
        base = {"metric": "acc", "op": ">", "value": 0.5,
                "source": "results/out.json"}
        base.update(c)
        cfg = self.write_goal(criteria=[base])
        self.results(payload, base["source"]) if payload is not None else None
        return loop.check_criteria(cfg)

    def test_bool_is_not_a_number(self):
        ok, res = self.crit({"metrics": {"acc": True}})
        self.assertFalse(ok, "`True > 0.5` read as a met threshold")
        self.assertIn("boolean", res[0]["why"])
        ok, _ = self.crit({"metrics": {"acc": False}}, op=">=", value=0)
        self.assertFalse(ok, "a recorder must not accept `false`")

    def test_nan_and_inf_fail(self):
        ok, res = self.crit('{"metrics": {"acc": NaN}}', op="!=", value=1)
        self.assertFalse(ok, "`NaN != 1` read as a met threshold")
        self.assertIn("finite", res[0]["why"])
        ok, _ = self.crit('{"metrics": {"acc": Infinity}}', op=">=",
                          value=1e308)
        self.assertFalse(ok)
        ok, _ = self.crit('{"metrics": {"acc": -Infinity}}', op="<=",
                          value=0)
        self.assertFalse(ok)

    def test_null_inside_metrics_does_not_fall_back(self):
        """A writer that emits `null` on its failure path must read red
        even when a stale top-level key carries the old number."""
        ok, res = self.crit({"metrics": {"acc": None}, "acc": 0.95})
        self.assertFalse(ok)
        self.assertIsNone(res[0]["actual"])

    def test_metric_absent_from_metrics_still_reads_the_flat_key(self):
        ok, _ = self.crit({"metrics": {"other": 1}, "acc": 0.95})
        self.assertTrue(ok)

    def test_source_outside_the_project_is_rejected(self):
        outside = Path(tempfile.mkdtemp(prefix="cdd-out-")).resolve()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "x.json").write_text('{"acc": 0.9}')
        for src in (str(outside / "x.json"),
                    "../" + outside.name + "/x.json"):
            cfg = self.write_goal(criteria=[{
                "metric": "acc", "op": ">", "value": 0.5, "source": src}])
            ok, res = loop.check_criteria(cfg)
            self.assertFalse(ok, f"{src} was read as evidence")
            self.assertIn("inside the project", res[0]["why"])

    def test_validate_goal_refuses_a_source_outside_the_project(self):
        cfg = self.write_goal(criteria=[{
            "metric": "acc", "op": ">", "value": 0.5,
            "source": "/tmp/x.json"}])
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.validate_goal(cfg)
        self.assertIn("inside the project", err.getvalue())


class TestRegressionEvidence(DriverCase):

    def test_evidence_names_the_regressed_criterion(self):
        """`regressed` holds `metric@source` keys; the evidence filter
        compared them with bare metric names, so the RETRY that a
        regression buys carried no evidence at all."""
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal(evaluation_cadence="final-pass")
        self.results({"metrics": {"acc": 0.5}})
        n = {"gen": 0}

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                n["gen"] += 1
                self.results({"metrics": {"acc": 0.0 if n["gen"] == 1
                                          else 0.5}})
            return "done"
        loop.claude = fake
        st = self.iterate_state(criteria_green=["acc@results/out.json"])
        loop.phase_iterate(cfg, st)
        rows = [r for r in self.ledger()
                if "regression" in str(r.get("reason"))]
        self.assertTrue(rows)
        self.assertTrue(rows[0]["evidence"],
                        "the regression's evidence list is empty")
        self.assertIn("acc", rows[0]["evidence"][0])


class TestBodyChecklistIsNotDone(DriverCase):

    def test_body_checklist_does_not_complete_ticket(self):
        """Any `- [x]` line in a ticket body marked the ticket done, so
        a ticked bullet inside a Spec skipped the ticket silently."""
        plan = PLAN.replace(
            "**Boundary:** src/\n",
            "**Spec:**\n- [x] reuse the existing loader\n- [ ] add the "
            "writer\n**Boundary:** src/\n", 1)
        got = list(loop.tickets(plan))
        self.assertEqual([d for _, _, _, d in got], [False, False])


class TestPlaceholderOutput(DriverCase):
    """The output gate reads an **Output:** path literally, so
    `results/run_k<k>.json` could never exist and cost a RETRY plus a
    replan (tauJudgeExp p4)."""

    def plan(self, output):
        return ("# Plan\n\n### Phase 1, Step 1: Smoke\n"
                f"**Output:** {output}\n"
                "**Boundary:** src/run.py, results/p4/\n"
                "**Run Command:** python3 src/run.py\n")

    def cfg(self):
        return self.write_goal(criteria=[{
            "metric": "acc", "op": ">", "value": 0,
            "source": "results/other/out.json"}])

    def test_placeholder_path_is_rejected_at_the_plan_gate(self):
        p = loop.plan_problems(
            self.cfg(), self.plan("`results/p4/smoke_k<k>_g<gmu>.json`"))
        self.assertEqual(len(p), 1)
        self.assertIn("<k>", p[0])
        self.assertIn("Phase 1, Step 1", p[0])

    def test_glob_and_concrete_paths_are_accepted(self):
        self.assertEqual(loop.plan_problems(
            self.cfg(),
            self.plan("results/p4/smoke_k*.json, results/p4/a.json")), [])

    def test_angle_brackets_outside_a_boundary_path_are_prose(self):
        self.assertEqual(loop.plan_problems(
            self.cfg(),
            self.plan("results/p4/report.html with a <table> per arm; "
                      "see logs/trial-<n>.log")), [])


class TestStateFile(DriverCase):

    def test_save_is_atomic(self):
        """A write that dies half-way must leave the previous state
        readable: save() truncated the file it was replacing."""
        good = {"phase": "iterate", "iteration": 7, "spent_usd": 41.5}
        loop.save(loop.STATE, good)
        real = Path.write_text

        def dies_half_way(self_, data, *a, **k):
            real(self_, data[:len(data) // 2], *a, **k)
            raise OSError("disk full")
        Path.write_text = dies_half_way
        try:
            with self.assertRaises(OSError):
                loop.save(loop.STATE, dict(good, iteration=8))
        finally:
            Path.write_text = real
        self.assertEqual(loop.load(loop.STATE, None), good)

    def test_corrupt_state_refuses_to_start(self):
        """load() answered a corrupt loop-state.json with the fresh
        default: the resume became a new loop at phase `plan`, spend 0,
        with the evidence gate skipped because the file exists."""
        loop.STATE.write_text('{"phase": "iterate", "iterat')
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.load_state()
        self.assertIn("loop-state.json", err.getvalue())

    def test_absent_state_is_a_fresh_loop(self):
        st = loop.load_state()
        self.assertEqual((st["phase"], st["iteration"]), ("plan", 0))

    def test_attempt_count_survives_restart(self):
        """The attempt counter and the rejecting verdict were locals: a
        driver restart handed the ticket three fresh attempts and
        dispatched attempt "1" with no word of why the last one failed."""
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        prompts, verdicts, died = [], ["RETRY"], []

        class DriverDied(BaseException):
            pass

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                prompts.append(prompt)
                if len(prompts) == 2 and not died:
                    died.append(1)
                    raise DriverDied               # mid-attempt 2
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": verdicts.pop(0) if verdicts else "PASS",
                     "reason": "the writer rounds twice",
                     "evidence": ["pytest: 1 failed"]}))
            return "done"
        loop.claude = fake
        with self.assertRaises(DriverDied):
            loop.phase_iterate(cfg, self.iterate_state())
        del prompts[:]
        loop.phase_iterate(cfg, loop.load(loop.STATE, None))
        self.assertIn("This is attempt 2", prompts[0])
        self.assertIn("the writer rounds twice", prompts[0])
        first = [r["attempt"] for r in self.ledger()
                 if r["ticket"] == "Phase 1, Step 1"]
        self.assertEqual(first, [1, 2])

    def test_a_finished_ticket_leaves_no_attempt_behind(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": ["x"]}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        self.assertNotIn("attempt", loop.load(loop.STATE, {}))


class TestBudgetReloadAndCaps(DriverCase):

    def test_reload_merges_not_replaces(self):
        """An edit that dropped a key reverted that cap to the Python
        default -- for `max_usd`, to no cap at all."""
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        self.write_goal(budgets={"max_iterations": 12})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"],
                         {"max_iterations": 12, "max_usd": 10})

    def test_reload_refuses_a_cap_that_is_not_a_number(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        self.write_goal(budgets={"max_iterations": 8, "max_usd": "20"})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 10)
        self.assertTrue(any(e["event"] == "budgets_rejected"
                            for e in self.events()))

    def replan(self, replans):
        calls = []
        loop.claude = lambda _st, role, *a, **k: calls.append(role) or ""
        (self.tmp / "Plan.md").write_text(PLAN)
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_replans": 3})
        st = self.iterate_state(replans=replans, phase="plan")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                loop.phase_plan(cfg, st, "the premise was wrong")
        except SystemExit:
            pass
        return calls

    def test_a_replan_past_the_cap_buys_no_planner(self):
        """`replans > cap` was first read after the Planner of replan
        cap+1 had been paid for."""
        self.assertEqual(self.replan(4), [])
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("max_replans", esc[0]["detail"])
        self.assertEqual(loop.load(loop.STATE, {}).get("replan_reason"),
                         "the premise was wrong",
                         "the queued replan must survive a raised cap")

    def test_a_replan_at_the_cap_is_still_planned(self):
        self.assertEqual(self.replan(3), ["planner"])

class TestGoalBudgetsAndType(DriverCase):
    VALID = dict(TestValidateGoal.VALID)

    def dies(self, cfg, needle):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.validate_goal(cfg)
        self.assertIn(needle, err.getvalue())

    def test_max_usd_required(self):
        """`budgets` only had to be non-empty, and an absent `max_usd`
        is read as 1e9: a loop with no spend cap passed the gate."""
        self.dies(dict(self.VALID, budgets={"max_iterations": 5}),
                  "max_usd")

    def test_a_cap_must_be_a_number(self):
        self.dies(dict(self.VALID, budgets={"max_usd": "12"}), "max_usd")
        self.dies(dict(self.VALID, budgets={"max_usd": 12,
                                            "max_replans": True}),
                  "max_replans")

    def test_type_must_be_known(self):
        self.dies(dict(self.VALID, type="experimnt"), "type")
        cfg = {k: v for k, v in self.VALID.items() if k != "type"}
        self.dies(cfg, "type")


class TestTrialIsNeverOrphaned(DriverCase):

    def test_monitor_exception_still_kills_the_trial(self):
        """Nothing wrapped the poll loop, so any exception on the
        Monitor path left the trial's process group running with no
        driver watching it."""
        loop.time = FakeClock(step=600.0)
        pidfile = self.tmp / "trial.pid"
        real_sleep = self._real_time.sleep

        def alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        def fake():
            for _ in range(300):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                real_sleep(0.01)
            raise RuntimeError("the poll path blew up")
        loop.gpu_util = fake
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = (f"**Trial:** echo $$ > {pidfile}; sleep 30\n"
                f"**Monitor Profile:** none")
        try:
            with self.assertRaises(RuntimeError):
                loop.run_trial("T", body, {"iteration": 1}, cfg)
            pid = int(pidfile.read_text())
            real_sleep(0.3)
            self.assertFalse(alive(pid), "the trial outlived the driver's "
                                         "exception")
        finally:
            if pidfile.exists() and pidfile.read_text().strip():
                try:
                    os.killpg(int(pidfile.read_text()), 9)
                except (ProcessLookupError, PermissionError):
                    pass


class TestDispatchFailures(DriverCase):

    def stub(self, fn):
        real = loop.subprocess
        seen = []

        def run(cmd, *a, **k):
            seen.append(cmd)
            return fn(len(seen), cmd)
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT,
            TimeoutExpired=real.TimeoutExpired)
        return seen

    @staticmethod
    def result(**kw):
        out = {"total_cost_usd": 1.0, "result": "fine"}
        out.update(kw)
        return types.SimpleNamespace(stdout=json.dumps(out), stderr="",
                                     returncode=1 if kw.get("is_error")
                                     else 0)

    def test_timeout_expired_is_a_dead_session(self):
        """subprocess.run(timeout=) raised straight through claude() and
        out of the driver. A session that used its whole timeout is not
        bought a second one."""
        def boom(n, cmd):
            raise subprocess.TimeoutExpired(cmd, 7200)
        seen = self.stub(boom)
        st = {"spent_usd": 0.0}
        self.write_goal()
        self.assertEqual(loop.claude(st, "evaluator", "p"), "")
        self.assertTrue(st["session_died"])
        self.assertIn("timed out", st["session_died_why"])
        self.assertEqual(len(seen), 1)

    def test_budget_exhausted_is_not_redispatched(self):
        """`error_max_budget_usd` read as a dead session: 30 s later the
        same prompt met the same cap and was paid for again."""
        seen = self.stub(lambda n, cmd: self.result(
            is_error=True, subtype="error_max_budget_usd",
            total_cost_usd=3.0, result=None))
        st = {"spent_usd": 0.0}
        self.write_goal()
        loop.claude(st, "generator", "p")
        self.assertEqual(len(seen), 1)
        self.assertEqual(st["spent_usd"], 3.0)
        self.assertTrue(st["session_died"])
        self.assertIn("max_usd", st["session_died_why"])

    def test_argv_caps_the_session_at_what_the_loop_has_left(self):
        seen = self.stub(lambda n, cmd: self.result())
        self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        loop.claude({"spent_usd": 4.0}, "planner", "p")
        cmd = seen[0]
        self.assertIn("--max-budget-usd", cmd)
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "6.00")

    def test_errored_session_counts_in_roles(self):
        """An errored-but-parsed session was billed to spent_usd and not
        to its role, so the journal's role table under-reported."""
        seen = self.stub(lambda n, cmd: self.result(
            is_error=True, total_cost_usd=0.5, result="API Error")
            if n == 1 else self.result(total_cost_usd=2.0))
        st = {"spent_usd": 0.0}
        self.write_goal()
        loop.claude(st, "evaluator", "p")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.5)
        self.assertEqual(st["roles"]["evaluator"]["usd"], 2.5)

    def test_session_done_carries_the_token_counts(self):
        self.stub(lambda n, cmd: self.result(usage={
            "input_tokens": 10, "cache_creation_input_tokens": 700,
            "cache_read_input_tokens": 5000, "output_tokens": 30}))
        self.write_goal()
        loop.claude({"spent_usd": 0.0}, "evaluator", "p")
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual(done[0]["tokens"],
                         {"input": 10, "cache_write": 700,
                          "cache_read": 5000, "output": 30})


class TestLedgerHandlesAreClosed(DriverCase):

    def test_a_stopped_generator_leaves_no_open_handle(self):
        import gc
        import warnings
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                return "STATUS: stopped\nthe Spec contradicts itself"
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "ESCALATE", "reason": "spec gap",
                 "evidence": ["x"]}))
            return ""
        loop.claude = fake
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            loop.phase_iterate(cfg, self.iterate_state())
            gc.collect()
        self.assertEqual([str(w.message) for w in caught
                          if issubclass(w.category, ResourceWarning)], [])


class TestCarryEviction(DriverCase):

    def test_eviction_emits_event(self):
        """Past CARRY_MAX the oldest findings fell off the list with no
        trace -- and the oldest are the ones no session has resolved."""
        st = {"carry": [{"from": "t", "line": f"old {i}"}
                        for i in range(loop.CARRY_MAX)]}
        loop.absorb_carry(st, {"carry": ["new a", "new b"]}, "audit")
        self.assertEqual(len(st["carry"]), loop.CARRY_MAX)
        ev = [e for e in self.events() if e["event"] == "carry_evicted"]
        self.assertEqual(len(ev), 1)
        self.assertIn("old 0", ev[0]["detail"])
        self.assertIn("old 1", ev[0]["detail"])
        self.assertNotIn("old 2", ev[0]["detail"])

    def test_no_eviction_no_event(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["a"]}, "audit")
        self.assertEqual([e for e in self.events()
                          if e["event"] == "carry_evicted"], [])


class TestHookFailsClosed(DriverCase):

    def dies(self):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.machinery()
        return err.getvalue()

    def test_every_pretooluse_hook_blocks_on_failure(self):
        """A hook that crashes, times out or is missing is ALLOWED by
        default (cli_contract.sh); only `onFailure: block` denies."""
        shipped = json.loads((HERE.parent / "settings.json").read_text())
        hooks = [h for grp in shipped["hooks"]["PreToolUse"]
                 for h in grp["hooks"]]
        self.assertTrue(hooks)
        for h in hooks:
            self.assertEqual(h.get("onFailure"), "block", h)

    def test_machinery_refuses_a_hook_wired_to_fail_open(self):
        s = json.loads(loop.SETTINGS.read_text())
        for grp in s["hooks"]["PreToolUse"]:
            for h in grp["hooks"]:
                h.pop("onFailure", None)
        loop.SETTINGS.write_text(json.dumps(s))
        self.assertIn("onFailure", self.dies())

    def test_machinery_denies_a_protected_write(self):
        loop.machinery()                       # the real hook: passes
        self.assertTrue(any(e["event"] == "machinery_ok"
                            for e in self.events()))
        self.assertFalse((self.tmp / "logs" / "denials.log").exists(),
                         "the self-test must not log a denial of its own")

    def test_machinery_fails_when_the_hook_does_not_deny(self):
        (self.tmp / ".claude" / "hooks" / "enforce_authority.py"
         ).write_text("import sys\nsys.exit(0)\n")
        self.assertIn("did not deny", self.dies())

    def test_machinery_fails_when_hook_crashes(self):
        (self.tmp / ".claude" / "hooks" / "enforce_authority.py"
         ).write_text("raise RuntimeError('boom')\n")
        self.assertIn("did not deny", self.dies())


class TestTrialFieldProse(DriverCase):
    """R0 baseline run, 2026-11-10 (toy_experiment on 8.2.1): the
    Planner wrote the command in backticks and a remark on the next
    line. The whole field went to bash, which died on the remark's own
    backtick -- attempt 1 of a trial that never started."""

    def run_field(self, value):
        loop.time = FakeClock(step=0.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        out = self.tmp / "ran.txt"
        body = (f"**Trial:** {value.replace('OUT', str(out))}\n\n"
                f"**Monitor Profile:** none")
        ok = loop.run_trial("T", body, {"iteration": 1}, self.write_goal())
        return ok, out.read_text().strip() if out.exists() else None

    def test_a_remark_after_the_backticked_command_is_not_run(self):
        ok, ran = self.run_field(
            "`echo one > OUT`\n(the driver launches this; output goes "
            "to `logs/trial-1.log`)")
        self.assertTrue(ok)
        self.assertEqual(ran, "one")

    def test_a_multi_line_command_is_still_run_whole(self):
        ok, ran = self.run_field("echo one > OUT\necho two >> OUT")
        self.assertTrue(ok)
        self.assertEqual(ran, "one\ntwo")

    def test_command_substitution_inside_the_span_survives(self):
        ok, ran = self.run_field("`echo `echo inner` > OUT`")
        self.assertTrue(ok)
        self.assertEqual(ran, "inner")


class TestKillIsTermThenKill(DriverCase):
    """The driver's only kill was SIGKILL to the group: a trial could
    not close a file, stop a server or write what it had. Three loops in
    one deployment built an in-launch watchdog to stop themselves ahead
    of the driver (journal/from-taujudgeexp-retro-20261110.md, problem
    6). Probed 2026-11-10: a trial that handles SIGTERM cleans up; one
    that does not dies exactly as before."""

    def launch(self, script):
        out = self.tmp / "cleaned.txt"
        proc = subprocess.Popen(script.replace("OUT", str(out)), shell=True,
                                executable="/bin/bash", cwd=self.tmp,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._real_time.sleep(0.4)               # let the trap install
        return proc, out

    def stopped(self):
        return [e for e in self.events() if e["event"] == "trial_stopped"]

    def test_a_trial_that_handles_sigterm_cleans_up(self):
        proc, out = self.launch(
            "trap 'echo cleaned > OUT; exit 0' TERM; sleep 30 & wait")
        loop.kill_trial(proc)
        self.assertEqual(out.read_text().strip(), "cleaned")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(self.stopped()[0]["sigkill"])

    def test_a_trial_that_ignores_sigterm_is_killed_after_the_grace(self):
        loop.KILL_GRACE_SECONDS, real = 0.5, loop.KILL_GRACE_SECONDS
        self.addCleanup(setattr, loop, "KILL_GRACE_SECONDS", real)
        proc, _ = self.launch("trap '' TERM; sleep 30 & wait")
        t0 = self._real_time.time()
        loop.kill_trial(proc)
        self.assertLess(self._real_time.time() - t0, 5)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(self.stopped()[0]["sigkill"])

    def test_the_group_is_waited_for_not_only_the_shell(self):
        """With a pipeline or `a && b` the shell is the process the
        driver holds, and it dies at once while its child is still
        cleaning up. Returning then let the RETRY launch a second trial
        beside the first."""
        proc, out = self.launch(
            "bash -c 'trap \"sleep 1; echo cleaned > OUT; exit 0\" TERM; "
            "sleep 30 & wait' | cat")
        loop.kill_trial(proc)
        self.assertTrue(out.exists(),
                        "kill_trial returned while the trial's child was "
                        "still cleaning up")

    def test_the_fake_clock_cannot_stall_the_grace_period(self):
        loop.time = FakeClock(step=0.0)
        proc, _ = self.launch("sleep 30")
        loop.kill_trial(proc)
        self.assertIsNotNone(proc.poll())


class TestHookCorpus(unittest.TestCase):
    """8.2.3: the hook's decisions as data (hook_corpus.json).

    Sixty-five probes from the 2026-10-29 audit, the twelve denials of
    the tauJudgeExp deployment in the shape its journal recorded them,
    and one case per verdict this release changed. Every earlier hook
    fix shipped a test of the command that was wrongly decided; none
    shipped a list of what must stay decided the same way.
    """

    CORPUS = json.loads((HERE / "hook_corpus.json").read_text())

    def decide(self, case):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CDD_")}
        env["CLAUDE_PROJECT_DIR"] = self.CORPUS["project_dir"]
        if case["role"] is not None:
            env["CDD_ROLE"] = case["role"]
        if case["boundary"] is not None:
            env["CDD_BOUNDARY"] = case["boundary"]
        data = case.get("raw_stdin")
        if data is None:
            data = json.dumps({"tool_name": case["tool"],
                               "tool_input": case["input"]})
        r = subprocess.run([sys.executable, str(HOOK)], input=data,
                           capture_output=True, text=True, env=env,
                           cwd="/")
        return {0: "allow", 2: "deny"}.get(r.returncode,
                                           f"crash({r.returncode})")

    def test_every_case_is_decided_as_recorded(self):
        wrong = []
        for case in self.CORPUS["cases"]:
            got = self.decide(case)
            if got != case["expect"]:
                call = case["raw_stdin"] if "raw_stdin" in case else \
                    case["input"].get("command") or case["input"]
                wrong.append(f"{case['id']} [{case['role']}] expected "
                             f"{case['expect']}, got {got}: {call!r}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_the_corpus_is_well_formed(self):
        ids = [c["id"] for c in self.CORPUS["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        for c in self.CORPUS["cases"]:
            self.assertIn(c["expect"], ("allow", "deny"), c["id"])


class TestBoundaryIsAFileOrADirectory(DriverCase):
    """8.2.3: covers() and the hook's in_boundary() carried the same
    bare string-prefix clause; they lose it together, and a ticket with
    no Boundary is refused at the plan gate instead of at its first
    write."""

    def test_src_does_not_admit_src2_in_both(self):
        for entry, path, want in [("src", "src2/evil.py", False),
                                  ("src", "src/a.py", True),
                                  ("src/", "src", True),
                                  ("results/e010-l1", "results/e010-l1.json",
                                   False),
                                  ("results/out.json", "results/out.json",
                                   True),
                                  ("results/out.json", "results/out.json.bak",
                                   False)]:
            self.assertEqual(loop.covers(entry, path), want, (entry, path))
            self.assertEqual(hook.in_boundary(path, [entry]), want,
                             (entry, path))

    def test_a_ticket_without_a_boundary_is_refused_at_the_plan_gate(self):
        plan = ("# Plan\n\n### Phase 1, Step 1: Build\n"
                "**Spec:** write the thing\n"
                "**Run Command:** pytest\n\n"
                "### Phase 1, Step 2: Check\n"
                "**Boundary:** none (no files touched)\n"
                "**Run Command:** pytest\n")
        p = loop.plan_problems(self.write_goal(), plan)
        self.assertEqual(len(p), 1, p)
        self.assertIn("Phase 1, Step 1", p[0])
        self.assertIn("Boundary", p[0])


class TestDocsTruth(unittest.TestCase):
    """8.2.3: the two things about the prose a machine can hold it to.

    The 2026-10-29 audit found the rule files naming a gate count the
    code did not run and behaviours the hook did not enforce. A sentence
    cannot be tested; a function it names can, and so can its length.
    """

    REPO = HERE.parent.parent
    PROSE = ["CLAUDE.md", "README.md", ".claude/rules", ".claude/agents",
             "skills"]
    # MAINTENANCE.md, "Word caps".
    CAPS = {"CLAUDE.md": 1200,
            ".claude/rules/loop-protocol.md": 2000,
            ".claude/rules/task-ticket-format.md": 1550,
            ".claude/agents/cdd-evaluator.md": 1850,
            "skills/mode-loop/SKILL.md": 3500}
    DEFAULT_CAPS = {".claude/rules": 1200, ".claude/agents": 1000,
                    "skills": 2000}

    def files(self):
        out = []
        for entry in self.PROSE:
            path = self.REPO / entry
            if path.is_dir():
                out += sorted(path.rglob("*.md"))
            elif path.exists():       # a fresh deployment has no README
                out.append(path)
        return out

    def test_protocol_names_existing_functions(self):
        defined = set(re.findall(r"^def (\w+)", (HERE / "loop.py").read_text(),
                                 re.M))
        defined |= set(re.findall(r"^def (\w+)", HOOK.read_text(), re.M))
        missing = []
        for f in self.files():
            for name in set(re.findall(r"`(\w+)\(\)`", f.read_text())):
                if name not in defined:
                    missing.append(f"{f.relative_to(self.REPO)}: {name}()")
        self.assertEqual(missing, [])

    def test_word_caps(self):
        over = []
        for f in self.files():
            rel = str(f.relative_to(self.REPO))
            cap = self.CAPS.get(rel) or next(
                (c for d, c in self.DEFAULT_CAPS.items()
                 if rel.startswith(d + "/")), None)
            if cap is None:
                continue
            n = len(f.read_text().split())
            if n > cap:
                over.append(f"{rel}: {n} words, cap {cap}")
        self.assertEqual(over, [])

    def test_the_loop_generator_is_not_told_to_commit(self):
        gen = (self.REPO / ".claude/agents/cdd-generator.md").read_text()
        self.assertIn("NEVER run git", gen)
        proto = (self.REPO / ".claude/rules/generator-protocol.md"
                 ).read_text()
        self.assertIn("In loop mode the driver", proto)


class TestGoalProbe(DriverCase):
    """8.2.4: a bar the loop stops on names where its number came from.

    The rule has been prose since 8.1.20 (mode-loop, step 2) and three
    retros later it is still the largest source of replans: 7 of 10
    loops in one deployment amended a bar, and 10 of 19 replans were a
    pre-registered bar meeting reality
    (journal/from-taujudgeexp-retro-20261110.md, problem 1; before it,
    six of seven deployments in journal/retro-20261015-cross-project.md,
    S2). The contract review caught it -- after a Planner was paid for.
    """

    def goal(self, **crit):
        base = {"metric": "parse_fail_rate", "op": "<=", "value": 0.05,
                "source": "results/x/judge.json"}
        base.update(crit)
        return dict(TestValidateGoal.VALID, criteria=[base])

    def refused(self, cfg):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.validate_goal(cfg)
        return err.getvalue()

    def test_a_stopping_bar_without_a_probe_refuses_to_start(self):
        msg = self.refused(self.goal())
        self.assertIn("probe", msg)
        self.assertIn("parse_fail_rate", msg)
        self.assertIn(">= 0", msg, "the message must offer the recorder")

    def test_an_empty_probe_is_not_a_probe(self):
        self.refused(self.goal(probe="  "))
        self.refused(self.goal(probe=None))
        self.refused(self.goal(probe=["ran it"]))

    def test_a_probe_is_accepted(self):
        loop.validate_goal(self.goal(
            probe="python -m judge smoke --n 40 -> parse_fail 1/40 = 0.025"))

    def test_a_bar_true_by_construction_says_so(self):
        loop.validate_goal(self.goal(
            metric="n_sections_missing", op="==", value=0,
            probe="by construction: the template lists the 14 sections"))

    def test_a_recorder_needs_no_probe(self):
        loop.validate_goal(self.goal(op=">=", value=0))
        loop.validate_goal(self.goal(op=">=", value=0.0))

    def test_only_the_exact_recorder_form_is_exempt(self):
        self.refused(self.goal(op=">", value=0))
        self.refused(self.goal(op=">=", value=0.5))
        self.refused(self.goal(op="<=", value=0))

    def test_an_amended_bar_without_a_probe_is_refused_at_the_gate(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": ">", "value": 0.9,
                                   "source": "results/out.json"}])
        loop.reload_criteria(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.0)
        ev = [e for e in self.events()
              if e["event"] == "criteria_amendment_refused"]
        self.assertEqual(len(ev), 1)
        self.assertIn("probe", ev[0]["detail"])

    def test_converting_to_a_recorder_at_the_gate_needs_no_probe(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": ">=", "value": 0,
                                   "source": "results/out.json"}])
        loop.reload_criteria(cfg)
        self.assertEqual(cfg["criteria"][0]["op"], ">=")

    def test_the_toy_goals_meet_the_contract_they_test(self):
        for name in ("toy_project.sh", "toy_experiment.sh"):
            src = (HERE / name).read_text()
            body = src.split("cat > Goal.md <<'GOALEOF'\n", 1)[1]
            loop.GOAL_MD.write_text(body.split("\nGOALEOF\n", 1)[0])
            self.assertEqual(loop.contract_error(loop.GOAL_MD), "", name)
            self.assertEqual(loop.goal_problems(
                loop.read_contract(loop.GOAL_MD)), [], name)


class TestEscalationKind(DriverCase):
    """8 of 10 escalations in one deployment were the outcome the Goal
    had pre-registered, and paged a human exactly like a fault
    (journal/from-opd-pipe-retro-20261025.md); three more in tauJudgeExp
    were a recorder's value. The verdict may now say so; nothing is
    routed differently."""

    def escalate_with(self, verdict):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})

        def fake(_st, role, prompt, *a, **k):
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(verdict))
            return "done"
        loop.claude = fake
        loop.phase_iterate(cfg, self.iterate_state())
        return [e for e in self.events() if e["event"] == "escalate"][-1]

    def test_a_result_escalation_is_labelled(self):
        e = self.escalate_with({"verdict": "ESCALATE", "evidence": [],
                                "reason": "24-read 0.38 < 0.40: stop rule",
                                "escalation_kind": "result"})
        self.assertEqual(e.get("escalation"), "result")

    def test_an_unknown_kind_is_dropped_not_trusted(self):
        e = self.escalate_with({"verdict": "ESCALATE", "evidence": [],
                                "reason": "x", "escalation_kind": "vibes"})
        self.assertNotIn("escalation", e)

    def test_the_journal_counts_escalations_by_kind(self):
        self.escalate_with({"verdict": "ESCALATE", "evidence": [],
                            "reason": "stop rule fired",
                            "escalation_kind": "result"})
        cfg = self.write_goal()
        rec = loop.write_journal(cfg, loop.load(loop.STATE, {}))
        self.assertIn("escalations: 1 (result 1)", rec.read_text())


class TestFieldStopsAtARule(DriverCase):
    """toy_experiment on 8.2.4, 2026-11-10: the ticket's last field was
    `**Boundary:** `configs/lr-0.05.json`` and a `---` rule followed
    it before the next section. field() ran to the next heading, the
    rule travelled into CDD_BOUNDARY, the entry matched nothing, and
    the Generator's one Write was denied as outside its Boundary."""

    PLAN_TAIL = ("# Plan\n\n### Phase 1, Step 3: Trial 2\n"
                 "**Trial:** python3 bench/train.py --config configs/b.json\n"
                 "\n---\n\n"
                 "### Phase 1, Step 4: Report\n"
                 "**Boundary:** `configs/lr-0.05.json`\n\n---\n\n"
                 "## Global Regression Test Phase\n\nprose\n")

    def test_a_horizontal_rule_ends_a_field(self):
        got = {tid: body for tid, _t, body, _d in loop.tickets(self.PLAN_TAIL)}
        self.assertEqual(loop.field(got["Phase 1, Step 4"], "Boundary"),
                         "`configs/lr-0.05.json`")
        self.assertEqual(loop.trial_command(got["Phase 1, Step 3"]),
                         "python3 bench/train.py --config configs/b.json")

    def test_the_hook_admits_the_file_the_ticket_names(self):
        got = {tid: body for tid, _t, body, _d in loop.tickets(self.PLAN_TAIL)}
        env = {**os.environ, "CDD_ROLE": "generator",
               "CLAUDE_PROJECT_DIR": "/repo",
               "CDD_BOUNDARY": loop.field(got["Phase 1, Step 4"], "Boundary")}
        r = subprocess.run(
            [sys.executable, str(HOOK)], env=env, text=True, cwd="/",
            capture_output=True, input=json.dumps(
                {"tool_name": "Write",
                 "tool_input": {"file_path": "configs/lr-0.05.json"}}))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dashes_inside_a_value_are_not_a_rule(self):
        body = "**Trial:** python3 run.py --- --flag\n**Boundary:** src/\n"
        self.assertEqual(loop.field(body, "Trial"),
                         "python3 run.py --- --flag")


class TestKillGraceAcrossEnvironments(DriverCase):
    """Probed 2026-11-10 in a container whose PID 1 never reaps: a
    trial's dead children stay zombies, a zombie still answers signal
    0, and kill_trial() waited the whole grace period -- 30.0 s on a
    group in which nothing was running -- then logged a SIGKILL."""

    def zombie_group(self):
        """A leader plus one member of its group that will stay a
        zombie when killed, because its parent (this process) does not
        wait for it. Same session as the test, so the member may join
        the leader's group."""
        quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL)

        def reap(p):
            if p.poll() is None:
                p.kill()
            p.wait()
        leader = subprocess.Popen(["sleep", "300"], preexec_fn=os.setpgrp,
                                  **quiet)
        self.addCleanup(reap, leader)
        member = subprocess.Popen(
            ["sleep", "300"],
            preexec_fn=lambda: os.setpgid(0, leader.pid), **quiet)
        self.addCleanup(reap, member)
        self._real_time.sleep(0.2)
        return leader, member

    def test_a_group_of_zombies_is_not_waited_for(self):
        leader, member = self.zombie_group()
        t0 = self._real_time.time()
        loop.kill_trial(leader)                     # grace: 30 s
        took = self._real_time.time() - t0
        self.assertLess(took, 5, f"waited {took:.1f} s on dead processes")
        stopped = [e for e in self.events() if e["event"] == "trial_stopped"]
        self.assertFalse(stopped[0]["sigkill"])

    def test_group_alive_ignores_zombies(self):
        leader, member = self.zombie_group()
        pgid = leader.pid
        self.assertTrue(loop.group_alive(pgid))
        os.killpg(pgid, 9)
        leader.wait()
        self._real_time.sleep(0.2)                  # member: now a zombie
        self.assertFalse(loop.group_alive(pgid))

    def test_the_goal_sets_the_grace_period(self):
        """30 s is a default, not a law: a trial that needs longer to
        shut down says so once per loop, in goal.json."""
        self.assertEqual(loop.kill_grace({}), loop.KILL_GRACE_SECONDS)
        self.assertEqual(loop.kill_grace({"monitor": {"kill_grace_s": 120}}),
                         120)
        self.assertEqual(loop.kill_grace({"monitor": {"kill_grace_s": "x"}}),
                         loop.KILL_GRACE_SECONDS)
        proc = subprocess.Popen("trap '' TERM; sleep 30 & wait", shell=True,
                                executable="/bin/bash",
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._real_time.sleep(0.4)
        t0 = self._real_time.time()
        loop.kill_trial(proc, loop.kill_grace(
            {"monitor": {"kill_grace_s": 0.5}}))
        self.assertLess(self._real_time.time() - t0, 5)
        stopped = [e for e in self.events() if e["event"] == "trial_stopped"]
        self.assertTrue(stopped[0]["sigkill"])
        self.assertIn("0.5 s", stopped[0]["detail"])

    def test_a_grace_period_must_be_a_number(self):
        cfg = dict(TestValidateGoal.VALID,
                   monitor={"interval_min": 5, "kill_grace_s": "long"})
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.validate_goal(cfg)
        self.assertIn("kill_grace_s", err.getvalue())
        loop.validate_goal(dict(TestValidateGoal.VALID,
                                monitor={"kill_grace_s": 90}))


class TestBoundaryIsPathsNotProse(DriverCase):
    """toy_experiment on the 8.2.4 head, 2026-11-10: the Planner wrote
    `**Boundary:** `configs/lr_0_05.json` -- the ONLY file the
    Generator writes. `configs/baseline.json` is shipped ...`. No
    entry of that field is a path, the plan gate said nothing, and the
    Generator's one Write was denied. Reading the backticked names out
    of the prose would have ADMITTED the two files the sentence
    excludes, so the field is refused, not interpreted."""

    PROSE = ("`configs/lr_0_05.json` — the ONLY file the Generator\n"
             "writes. `configs/baseline.json` is shipped/immutable and "
             "never enters\na Boundary (Goal.md Protocol #4); "
             "`bench/train.py` likewise.")

    def plan(self, boundary):
        return ("# Plan\n\n### Phase 1, Step 3: Trial 2\n"
                f"**Boundary:** {boundary}\n"
                "**Trial:** `python3 bench/train.py`\n")

    def cfg(self):
        return self.write_goal(criteria=[{
            "metric": "m", "op": ">=", "value": 0,
            "source": "results/metrics.json"}])

    def test_prose_in_a_boundary_is_refused_at_the_plan_gate(self):
        p = loop.plan_problems(self.cfg(), self.plan(self.PROSE))
        self.assertEqual(len(p), 1, p)
        self.assertIn("Phase 1, Step 3", p[0])
        self.assertIn("not a path", p[0])

    def test_paths_and_none_are_accepted(self):
        for ok in ("`configs/lr_0_05.json`",
                   "src/a.py, `tests/test_a.py`, results/x/",
                   "\n- `src/a.py`\n- `tests/test_a.py`",
                   "none (no files touched)",
                   "none — the Generator writes nothing on this ticket",
                   "`src/a.py`\n\n<!-- reviewed -->",
                   "/home/x/data/pb-judge/p6-report/"):
            self.assertEqual(loop.plan_problems(self.cfg(), self.plan(ok)),
                             [], ok)

    def test_the_hook_is_handed_the_list_the_driver_parsed(self):
        """A bulleted Boundary was one long entry to the hook (it splits
        on commas only) and several entries to the driver."""
        body = self.plan("\n- `src/a.py`\n- `tests/test_a.py`")
        self.assertEqual(loop.boundary_arg(body), "src/a.py,tests/test_a.py")
        self.assertEqual(loop.boundary_arg(self.plan("none (no files)")),
                         "none")
        env = {**os.environ, "CDD_ROLE": "generator",
               "CLAUDE_PROJECT_DIR": "/repo",
               "CDD_BOUNDARY": loop.boundary_arg(body)}
        for path, want in (("tests/test_a.py", 0), ("src/b.py", 2)):
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True, cwd="/",
                capture_output=True, input=json.dumps(
                    {"tool_name": "Write", "tool_input": {"file_path": path}}))
            self.assertEqual(r.returncode, want, (path, r.stderr))

    def test_the_generator_is_dispatched_with_that_list(self):
        (self.tmp / "Plan.md").write_text(
            "# Plan\n\n### Phase 1, Step 1: T\n**Boundary:**\n"
            "- `src/a.py`\n- `tests/test_a.py`\n")
        loop.git_commit = lambda msg: "deadbee"
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        seen = []

        def fake(_st, role, prompt, boundary="", *a, **k):
            if role == "generator":
                seen.append(boundary)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": ["x"]}))
            return "done"
        loop.claude = fake
        loop.phase_iterate(cfg, self.iterate_state())
        self.assertEqual(seen, ["src/a.py,tests/test_a.py"])


class TestRedLogSurvivesAResume(DriverCase):
    """8.2.5, journal/from-ifw-retro-20261201.md problem 1: a resume
    after an escalation started a new iteration, and the output gate
    asked for a red log under the new number although the ticket's
    tests had gone red, under the old one, before the escalation."""
    complete = TestOutputGate.complete
    ran = TestOutputGate.ran
    gates = TestOutputGate.gates

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(TDD_PLAN)
        loop.git_commit = lambda msg: "deadbee"

    def drive(self, st):
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "generator":
                self.complete()
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": []}))
            return "done"
        loop.claude = fake
        loop.phase_iterate(self.write_goal(), st)
        return calls

    def test_a_resumed_ticket_is_judged_on_its_first_red_log(self):
        (self.tmp / "logs" / "tdd-red-1.log").write_text("FAILED test_writes")
        st = self.iterate_state(iteration=1,
                                red_iter={"Phase 1, Step 1": 1})
        calls = self.drive(st)
        self.assertEqual(st["iteration"], 2)
        self.assertEqual(self.gates(), [])
        self.assertEqual(self.ledger()[0]["verdict"], "PASS")
        gen = [p for r, p in calls if r == "generator"][0]
        self.assertIn("Red log: logs/tdd-red-1.log", gen)

    def test_a_ticket_seen_first_now_uses_this_iteration(self):
        st = self.iterate_state(iteration=3)
        self.assertEqual(loop.red_log_n(st, "Phase 1, Step 1"), 3)
        st["iteration"] = 4
        self.assertEqual(loop.red_log_n(st, "Phase 1, Step 1"), 3)
        self.assertEqual(loop.load(loop.STATE, {})["red_iter"],
                         {"Phase 1, Step 1": 3})

    def test_a_cleared_gate_forgets_the_map(self):
        """A replan re-uses ticket IDs for different work."""
        cfg = self.write_goal()
        st = self.iterate_state(red_iter={"Phase 1, Step 1": 1})
        loop.flush_pregate = lambda what: ""
        loop.gate_cleared(cfg, st, "replan #1 approved")
        self.assertEqual(st["red_iter"], {})


class TestCriteriaAtResume(DriverCase):
    """8.2.5, journal/from-ifw-retro-20261201.md problem 8: an edit to
    goal.json's criteria made while the driver was stopped took effect
    at `start` with no `criteria_amended` event."""

    def amended(self):
        return [e for e in self.events() if e["event"] == "criteria_amended"]

    def test_an_edit_made_while_stopped_is_recorded_with_its_diff(self):
        cfg = self.write_goal()
        st = self.iterate_state(criteria=cfg["criteria"])
        cfg = self.write_goal(criteria=[dict(cfg["criteria"][0], value=0.5)])
        loop.criteria_at_resume(cfg, st)
        ev = self.amended()
        self.assertEqual(len(ev), 1)
        self.assertIn("while the driver was stopped", ev[0]["detail"])
        self.assertIn("-> > 0.5", ev[0]["detail"])
        self.assertEqual(st["criteria"], cfg["criteria"])

    def test_an_unchanged_contract_is_silent(self):
        cfg = self.write_goal()
        st = self.iterate_state(criteria=cfg["criteria"])
        loop.criteria_at_resume(cfg, st)
        self.assertEqual(self.amended(), [])

    def test_a_first_start_or_an_older_state_sets_the_baseline(self):
        cfg = self.write_goal()
        st = self.iterate_state()
        loop.criteria_at_resume(cfg, st)
        self.assertEqual(self.amended(), [])
        self.assertEqual(st["criteria"], cfg["criteria"])

    def test_a_cleared_gate_records_the_contract_it_approved(self):
        cfg = self.write_goal()
        st = self.iterate_state(criteria=[])
        loop.flush_pregate = lambda what: ""
        loop.gate_cleared(cfg, st, "plan approved")
        self.assertEqual(st["criteria"], cfg["criteria"])


class TestSymlinkedVenvIsIgnored(DriverCase):
    """8.2.5, journal/from-ifw-retro-20261201.md (L1c note): `.venv/`
    does not match the symlink seed_goal_files() makes."""

    def test_a_linked_venv_stays_out_of_a_feature_commit(self):
        loop.sh("git init -q .")
        real = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, real, True)
        (self.tmp / ".venv").symlink_to(real, target_is_directory=True)
        (self.tmp / ".gitignore").write_text(".venv/\n")
        loop.ensure_gitignore()
        status = loop.sh("git status --porcelain -uall").stdout
        self.assertNotIn(".venv", status)


class TestCarryDispositions(DriverCase):
    """8.2.6, journal/from-ifw-retro-20261201.md problem 2: the carry
    list only grew -- resolved findings stayed, audits re-wrote the ones
    they were handed (20-38 % of lines in tauJudgeExp-loop), and the cap
    evicted live guidance."""

    def kinds(self):
        return [e["event"] for e in self.events()]

    def test_items_get_ids_and_the_audit_is_told_to_use_them(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["a", "b"]}, "t1")
        self.assertEqual([i["id"] for i in st["carry"]], ["c1", "c2"])
        text = loop.carry_text(st, audit=True)
        self.assertIn("[c1] [t1] a", text)
        self.assertIn("`resolved`", text)

    def test_resolved_ids_leave_the_list_and_say_so(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["a", "b"]}, "t1")
        loop.absorb_carry(st, {"resolved": ["c1"]}, "t2")
        self.assertEqual([i["line"] for i in st["carry"]], ["b"])
        ev = [e for e in self.events() if e["event"] == "carry_resolved"]
        self.assertIn("[c1] a", ev[0]["detail"])

    def test_a_repeat_of_a_carried_finding_is_dropped(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["Test X has no negative case"]},
                          "t1")
        loop.absorb_carry(st, {"carry": ["test x  has no negative case",
                                         "new one"]}, "t2")
        self.assertEqual([i["line"] for i in st["carry"]],
                         ["Test X has no negative case", "new one"])
        self.assertIn("1 repeat(s)", self.events()[-1]["detail"])

    def test_backlog_lines_do_not_ride_later_dispatches(self):
        st = {}
        loop.absorb_carry(st, {"backlog": ["tests/test_config.py:24 is "
                                           "vacuous; no Boundary left"]},
                          "t1")
        self.assertEqual(st.get("carry", []), [])
        self.assertEqual(len(st["backlog"]), 1)
        self.assertEqual(loop.carry_text(st), "")
        self.assertIn("backlog", self.kinds())

    def test_an_evicted_finding_goes_to_the_backlog_not_away(self):
        st = {}
        loop.absorb_carry(st, {"carry": [f"f{i}" for i in range(25)]}, "t")
        self.assertEqual(len(st["carry"]), loop.CARRY_MAX)
        self.assertEqual([b["line"] for b in st["backlog"]],
                         [f"f{i}" for i in range(5)])

    def test_a_state_from_before_ids_is_numbered(self):
        st = {"carry": [{"from": "t0", "line": "old"}]}
        loop.absorb_carry(st, {"resolved": ["c1"]}, "t1")
        self.assertEqual(st["carry"], [])

    def test_the_final_audit_resolves_and_leaves_a_backlog(self):
        cfg = self.write_goal()
        self.results({"metrics": {"acc": 0.5}})
        st = self.iterate_state(phase="final_eval")
        loop.absorb_carry(st, {"carry": ["a", "b"]}, "t1")

        def fake(_st, role, prompt, *a, **k):
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "PASS", "reason": "ok", "evidence": [],
                 "resolved": ["c1"], "backlog": ["for a later loop"]}))
            return "done"
        loop.claude = fake
        loop.phase_final(cfg, st)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(loop.open_findings(st),
                         ["for a later loop (final audit)",
                          "b (t1; carried, never resolved)"])


class TestCarryMovesToTheBacklogById(DriverCase):
    """8.2.7, journal/from-toy-826-20261201.md: the first live audits
    wrote `c1: ...` into `backlog` three times without listing c1 in
    `resolved`; c1 stayed carried, and 3 findings became 7 backlog
    lines. The final audit also re-filed a README defect it could not
    see was already there."""

    def test_a_backlog_line_opening_with_a_carried_id_moves_it(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["cli.py leaks a handle", "b"]},
                          "Phase 1, Step 3")
        loop.absorb_carry(st, {"backlog": [
            "c1 [Phase 1, Step 3]: cli.py leaks a handle; no Boundary left"]},
            "Phase 1, Step 4")
        self.assertEqual([i["id"] for i in st["carry"]], ["c2"])
        self.assertEqual(len(st["backlog"]), 1)
        self.assertIn("carry_resolved", [e["event"] for e in self.events()])

    def test_an_id_inside_the_line_moves_nothing(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["a"]}, "t1")
        loop.absorb_carry(st, {"backlog": ["see c1 for context: x"]}, "t2")
        self.assertEqual([i["id"] for i in st["carry"]], ["c1"])

    def test_the_toy_sequence_leaves_one_line_per_finding(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["cli.py leaks a handle"]}, "P1S3")
        loop.absorb_carry(st, {"backlog": ["c1: cli.py leaks a handle"]},
                          "P1S4")
        loop.absorb_carry(st, {"backlog": ["README Test command fails"]},
                          "P2S1")
        self.assertNotIn("cli.py", loop.carry_text(st, audit=True)
                         .split("Already in the backlog")[0])
        self.assertEqual(len(loop.open_findings(st)), 2)

    def test_an_audit_is_shown_the_backlog_and_a_generator_is_not(self):
        st = {"backlog": [{"from": "P2S1", "line": "README Test fails"}]}
        audit = loop.carry_text(st, audit=True)
        self.assertIn("Already in the backlog", audit)
        self.assertIn("README Test fails", audit)
        self.assertEqual(loop.carry_text(st), "")
        st["carry"] = [{"id": "c1", "from": "t", "line": "x"}]
        self.assertIn("Already in the backlog",
                      loop.carry_text(st, audit=True))
        self.assertNotIn("Already in the backlog", loop.carry_text(st))
        self.assertIn("`c3: ...`", loop.carry_text(st, audit=True))


class TestDieNamesTheCommand(DriverCase):
    """8.2.7: a refused `close` printed `!! LOOP NOT STARTED` over its
    reason (journal/from-toy-826-20261201.md)."""
    run_cmd = TestPauseAfter.run_cmd

    def test_a_refused_signoff_names_signoff(self):
        self.write_goal()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                self.run_cmd("signoff")
        self.assertIn("!! loop.py signoff: REFUSED", err.getvalue())
        self.assertNotIn("LOOP NOT STARTED", err.getvalue())

    def test_a_start_keeps_its_heading(self):
        self.assertEqual(loop.DIE_HEAD, "LOOP NOT STARTED")


class TestCoreDocRatchet(DriverCase):
    """8.2.6, journal/from-pinchbench-retro-20261201.md problem 1: the
    Overview cap held while the rest of Architecture.md grew a section
    per loop. A core file over its cap may only shrink in a plan."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")

    def commit(self, rel, n):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("w " * n)
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")

    def test_growing_an_over_cap_file_is_refused(self):
        self.commit("Architecture.md", 21000)
        (self.tmp / "Architecture.md").write_text("w " * 21050)
        p = loop.core_doc_growth()
        self.assertEqual(len(p), 1)
        self.assertIn("Architecture.md is 21,050 words", p[0])
        self.assertIn("grew it from 21,000", p[0])

    def test_shrinking_an_over_cap_file_is_allowed(self):
        self.commit("Architecture.md", 21000)
        (self.tmp / "Architecture.md").write_text("w " * 20500)
        self.assertEqual(loop.core_doc_growth(), [])

    def test_growth_under_the_cap_is_allowed(self):
        self.commit("README.md", 100)
        (self.tmp / "README.md").write_text("w " * 2900)
        self.assertEqual(loop.core_doc_growth(), [])

    def test_a_new_nested_claude_md_over_its_cap_is_refused(self):
        self.commit("src/a.py", 1)
        (self.tmp / "src" / "CLAUDE.md").write_text("w " * 1600)
        (self.tmp / "CLAUDE.md").write_text("w " * 9000)     # the root's
        p = loop.core_doc_growth()
        self.assertEqual(len(p), 1)
        self.assertIn("src/CLAUDE.md", p[0])

    def test_it_runs_inside_plan_problems(self):
        self.commit("Architecture.md", 21000)
        (self.tmp / "Architecture.md").write_text("w " * 21001)
        self.assertTrue(any("may only shrink" in x for x in
                            loop.plan_problems(self.write_goal(),
                                               OUTPUT_PLAN)))

    def test_concept_over_its_cap_warns_on_the_gate_banner(self):
        (self.tmp / "Concept.md").write_text("w " * 2600)
        msg = loop.concept_oversize()
        self.assertIn("docs/status.md", msg)
        self.assertIn("core_doc_oversize",
                      [e["event"] for e in self.events()])
        (self.tmp / "Concept.md").write_text("w " * 100)
        self.assertEqual(loop.concept_oversize(), "")


class TestTicketHeadingForms(unittest.TestCase):
    """8.2.8: `### [ ] Phase 1, Step 1: Title` parsed as zero tickets
    (toy run on 8.2.7, 2026-12-01)."""

    PLAN = ("### [ ] Phase 1, Step 1: Setup\n**Boundary:** a\n"
            "### [x] Phase 1, Step 2: Done already\n**Boundary:** b\n"
            "### Phase 1, Step 3 [ ]: Trailing\n**Boundary:** c\n")

    def test_a_leading_checkbox_parses(self):
        t = list(loop.tickets(self.PLAN))
        self.assertEqual([x[0] for x in t], ["Phase 1, Step 1",
                         "Phase 1, Step 2", "Phase 1, Step 3"])
        self.assertEqual([x[1] for x in t], ["Setup", "Done already",
                                             "Trailing"])
        self.assertEqual([x[3] for x in t], [False, True, False])

    def test_marking_done_replaces_the_leading_checkbox(self):
        p = loop.mark_done(self.PLAN, "Phase 1, Step 1")
        self.assertIn("### Phase 1, Step 1 [x]: Setup", p)
        self.assertNotIn("[ ] Phase 1, Step 1", p)
        self.assertTrue(list(loop.tickets(p))[0][3])
        p = loop.mark_done(p, "Phase 1, Step 3")
        self.assertIn("### Phase 1, Step 3 [x]: Trailing", p)


class TestNoContractInAnyWording(unittest.TestCase):
    """8.2.8: both sentence forms of "no Test Contract" in one 8.2.7
    plan asked for a red log; the first cost a RETRY."""

    def needs_red(self, tc):
        return not loop.NO_CONTRACT.match(tc)

    def test_sentences_that_say_none(self):
        for tc in ("none", " N/A", "-", "none -- no new code, nothing to TDD.",
                   "\n- No application logic is introduced by this ticket "
                   "(scaffolding\n  only) -- no Test Contract.",
                   "None."):
            self.assertFalse(self.needs_red(tc), tc)

    def test_a_contract_that_names_a_case(self):
        for tc in ("\n- test_writes: input -> writes results/out.json",
                   "\n- No-arg call -> raises TypeError",
                   "\n- none_given: x → y",
                   "\n- `test_basic`: count_words('a') → {'a': 1}"):
            self.assertTrue(self.needs_red(tc), tc)

    def test_the_gate_skips_a_sentence_none(self):
        body = ("### Phase 1, Step 1: Setup\n**Output:** x\n"
                "**Test Contract:** none -- no new code, nothing to TDD.\n"
                "**Boundary:** x\n**Run Command:** true 2>&1 | tee "
                "logs/latest.log\n")
        gaps = loop.output_gaps(body, "Phase 1, Step 1", 1, 0, [], [])
        self.assertFalse(any("red run" in g for g in gaps), gaps)


class TestAuditLeavesNoTrace(DriverCase):
    """8.2.8: the Evaluator's planted failure went into the working tree
    through a heredoc the hook cannot read, its restore was denied, and
    the break was committed -- three audits of three in one toy run."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")
        (self.tmp / ".gitignore").write_text("logs/\n")
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "counter.py").write_text("raise TypeError\n")
        (self.tmp / "src" / "gone.py").write_text("x = 1\n")
        (self.tmp / "run.sh").write_text("#!/bin/sh\n")
        (self.tmp / "run.sh").chmod(0o755)
        loop.sh("git add -A && git commit -q -m base")
        # the Generator's uncommitted work is part of what is restored
        (self.tmp / "src" / "new.py").write_text("def f(): pass\n")

    def test_what_the_audit_changed_is_put_back(self):
        before = loop.tree_snapshot()
        self.assertTrue(before)
        (self.tmp / "src" / "counter.py").write_text("pass  # injected\n")
        (self.tmp / "src" / "new.py").write_text("broken\n")
        (self.tmp / "src" / "gone.py").unlink()
        (self.tmp / "run.sh").write_text("#!/bin/sh\nexit 1\n")
        (self.tmp / "src" / "stray.py").write_text("tmp\n")
        (self.tmp / "Evaluation.md").write_text("# audit\n")
        (self.tmp / "logs" / "audit.log").write_text("ran\n")
        got = loop.restore_tree(before, "evaluator")
        self.assertEqual(sorted(got), ["run.sh", "src/counter.py",
                                       "src/gone.py", "src/new.py",
                                       "src/stray.py"])
        self.assertEqual((self.tmp / "src/counter.py").read_text(),
                         "raise TypeError\n")
        self.assertEqual((self.tmp / "src/new.py").read_text(),
                         "def f(): pass\n")
        self.assertTrue((self.tmp / "src/gone.py").exists())
        self.assertFalse((self.tmp / "src/stray.py").exists())
        self.assertTrue(os.access(self.tmp / "run.sh", os.X_OK))
        self.assertTrue((self.tmp / "Evaluation.md").exists())
        self.assertTrue((self.tmp / "logs/audit.log").exists())
        ev = [e for e in self.events() if e["event"] == "audit_restored"]
        self.assertEqual(len(ev), 1)
        self.assertIn("src/counter.py", ev[0]["detail"])

    def test_a_clean_audit_restores_nothing(self):
        before = loop.tree_snapshot()
        (self.tmp / "Evaluation.md").write_text("# audit\n")
        self.assertEqual(loop.restore_tree(before, "evaluator"), [])
        self.assertNotIn("audit_restored",
                         [e["event"] for e in self.events()])

    def test_the_real_index_is_untouched(self):
        loop.tree_snapshot()
        self.assertIn("?? src/new.py",
                      loop.sh("git status --porcelain").stdout)

    def test_every_evaluator_dispatch_is_guarded(self):
        def fake(st, role, prompt, **k):
            (self.tmp / "src" / "counter.py").write_text("pass\n")
            (self.tmp / "verdict.json").write_text('{"verdict": "PASS"}')
            return ""
        loop.claude = fake
        loop.evaluator_verdict({}, "audit")
        self.assertEqual((self.tmp / "src/counter.py").read_text(),
                         "raise TypeError\n")
        self.assertTrue(loop.VERDICT.exists())

    def test_no_git_no_guard(self):
        shutil.rmtree(self.tmp / ".git")
        self.assertEqual(loop.tree_snapshot(), "")
        self.assertEqual(loop.restore_tree("", "evaluator"), [])


class TestBacklogLineInTheCarryField(DriverCase):
    """8.2.8: the final audit of the 8.2.8 toy run wrote `backlog: ...`
    as a carry line; it reached the backlog as "carried, never
    resolved" with the prefix still on it."""

    def test_it_is_filed_in_the_backlog(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["Backlog: the default -n is "
                                         "never tested", "keep x"]},
                          "final audit")
        self.assertEqual([i["line"] for i in st["carry"]], ["keep x"])
        self.assertEqual([b["line"] for b in st["backlog"]],
                         ["the default -n is never tested"])
        self.assertIn("backlog", [e["event"] for e in self.events()])


# ---------- 8.3.0: a project's own defaults, and other CLIs ------------

class TestProjectConfig(DriverCase):
    """8.3.0: what was set for the maintainer -- the Taipei clock, the
    4-hour gate reminder, the default models -- is a project's choice,
    in `.claude/cdd.json`."""

    def cdd(self, obj):
        p = self.tmp / ".claude" / "cdd.json"
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))

    def test_no_file_means_the_system_clock(self):
        want = datetime.now().astimezone().utcoffset()
        got = datetime.fromisoformat(loop.now()).utcoffset()
        self.assertEqual(got, want)

    def test_the_hook_logs_on_the_same_clock(self):
        self.cdd({"timezone": "Asia/Kolkata"})
        env = {**os.environ, "CDD_ROLE": "generator", "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": str(self.tmp)}
        subprocess.run([sys.executable, str(HOOK)], env=env, text=True,
                       capture_output=True, input=json.dumps(
                           {"tool_name": "Write", "tool_input": {
                               "file_path": str(self.tmp / "goal.json")}}))
        line = (self.tmp / "logs" / "denials.log").read_text()
        self.assertRegex(line.split("\t")[0], r"\+05:30$")

    def test_a_broken_file_stops_the_loop_before_anything_runs(self):
        for bad in ("{not json", {"timezone": "Mars/Olympus"},
                    {"timzone": "UTC"}, {"budgets": {"max_usd": "ten"}},
                    {"models": {"planner": "opus"}},
                    {"gate_remind_hours": 0}):
            self.cdd(bad)
            self.write_goal()
            with self.assertRaises(SystemExit, msg=str(bad)):
                loop.machinery()

    def test_models_and_effort_fall_back_to_it_before_the_builtins(self):
        self.cdd({"models": {"evaluator_audit": "claude-sonnet-5-5"},
                  "effort": {"generator": "high"}})
        cfg = self.write_goal()
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator_audit", "claude-sonnet-5-5", "high"))
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "high")
        cfg["effort"] = {"generator": "low"}          # goal.json wins
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "low")



class TestInit(DriverCase):
    """8.3.1, from walking `init` as a new user: it wrote the time zone
    only, --force wiped every other key, and a missing or logged-out CLI
    surfaced only at the first `start`."""

    def setUp(self):
        super().setUp()
        for n in ("cli_problem", "backend_problem", "asks_allowed", "ask"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
        loop.cli_problem = lambda: ""
        loop.backend_problem = lambda b: ""
        loop.asks_allowed = lambda argv: False
        self.asked = []

    def init(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop.phase_init(["init", *args])
        return out.getvalue()

    def answers(self, table):
        """Answer `init`'s questions from {prefix: [answers...]}; anything
        else gets Enter."""
        loop.asks_allowed = lambda argv: "--yes" not in argv

        def ask(q, default=""):
            self.asked.append(q)
            for prefix, queue in table.items():
                if q.startswith(prefix) and queue:
                    got = queue.pop(0)
                    return "" if got == "-" else (got or default)
            return default
        loop.ask = ask

    def cdd(self, obj):
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(obj))

    def test_a_flag_updates_its_key_and_force_never_drops_the_rest(self):
        self.init("--timezone", "Europe/Berlin")
        self.assertEqual(loop.project_cfg(), {"timezone": "Europe/Berlin"})
        self.cdd({"timezone": "Europe/Berlin",
                  "models": {"evaluator": "claude-sonnet-5-5"},
                  "budgets": {"max_iterations": 30}})
        self.init()                                 # no flag: zone kept
        self.assertEqual(loop.project_cfg()["timezone"], "Europe/Berlin")
        self.init("--timezone", "UTC", "--force")
        self.assertEqual(loop.project_cfg(), {
            "timezone": "UTC", "models": {"evaluator": "claude-sonnet-5-5"},
            "budgets": {"max_iterations": 30}})
        self.assertIn("unchanged", self.init("--timezone", "UTC"))

    def test_a_file_that_does_not_parse_needs_force(self):
        (self.tmp / ".claude" / "cdd.json").write_text("{oops")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.init()
        self.init("--force", "--timezone", "UTC")
        self.assertEqual(loop.project_cfg(), {"timezone": "UTC"})

    def test_the_interview_writes_only_what_differs_from_the_builtins(self):
        self.answers({"time zone": ["Asia/Taipei"], "CLIs": ["claude"],
                      "evaluator model": ["cursor:grok-4.7-high"],
                      "evaluator_audit model": ["agy:gemini-4-hydrogen-high"],
                      "generator effort": ["high"],
                      "planner effort": ["high"],          # = built-in
                      "max_iterations": ["25"]})
        out = self.init()
        self.assertEqual(loop.project_cfg(), {
            "timezone": "Asia/Taipei",
            "models": {"evaluator": "cursor:grok-4.7-high",
                       "evaluator_audit": "agy:gemini-4-hydrogen-high"},
            "effort": {"generator": "high"},
            "budgets": {"max_iterations": 25}})
        self.assertEqual(loop.project_cfg_problems(), [])
        for b in ("cursor", "agy"):                 # added and wired
            self.assertEqual(loop.wiring_problem(b), "", b)
        self.assertNotIn("evaluator effort", " ".join(self.asked))
        self.assertIn("agy: ok", out)

    def test_bad_answers_are_asked_again_and_dash_clears(self):
        self.cdd({"models": {"planner": "claude-sonnet-5-5"}})
        self.answers({"time zone": ["Mars/Olympus", "UTC"],
                      "CLIs": ["copilot", "claude"],
                      "planner model": ["-"],
                      "generator model": ["opus", "claude-opus-5-5"],
                      "strategist effort": ["huge", "medium"],
                      "max_wall_hours": ["soon", "12"]})
        self.init()
        self.assertEqual(loop.project_cfg(), {
            "timezone": "UTC", "models": {"generator": "claude-opus-5-5"},
            "effort": {"strategist": "medium"},
            "budgets": {"max_wall_hours": 12}})

    def test_an_unmetered_role_says_max_iterations_is_needed(self):
        self.answers({"evaluator model": ["agy:gemini-4-hydrogen-high"],
                      "max_iterations": ["many", ""]})
        out = self.init()
        self.assertNotIn("budgets", loop.project_cfg())
        self.assertIn("every Experiment.md must set it", out)
        q = [q for q in self.asked if q.startswith("max_iterations")]
        self.assertEqual(len(q), 2)
        self.assertIn("agy report no cost", q[0])

    def test_a_cli_that_is_not_ready_is_named_and_exits_1(self):
        loop.backend_problem = lambda b: (
            "A role runs on agy, and `agy` is not on PATH." if b == "agy"
            else "")
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, \
                contextlib.redirect_stdout(out):
            loop.phase_init(["init", "--yes", "--tools", "claude,agy"])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("agy: NOT READY", out.getvalue())
        self.assertIn("claude: ok", out.getvalue())
        self.assertEqual(loop.wiring_problem("agy"), "")   # still written
        self.assertIn("max_iterations", out.getvalue())     # the note


class TestModelIds(DriverCase):
    """8.3.0: Bedrock and Vertex spell a full Claude ID differently, and
    other CLIs' models are `<backend>:<model>`."""

    def test_accepted(self):
        for m in ("claude-opus-5-5", "claude-haiku-4-5-20251001",
                  "us.anthropic.claude-opus-4-5-20251101-v1:0",
                  "anthropic.claude-sonnet-4-5-20250929-v1:0",
                  "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
                  "claude-opus-4-5@20251101",
                  "cursor:grok-4.7-high", "agy:gemini-4-hydrogen-high",
                  "cursor:claude-opus-5-5-high"):
            self.assertEqual(loop.model_problem(m), "", m)

    def test_refused(self):
        for m in ("opus", "claude-opus", "default", "sonnet-5", "",
                  "cursor:auto", "agy:", "cursor:grok 4.7", None,
                  "gpt:gpt-5"):
            self.assertNotEqual(loop.model_problem(m), "", m)

    def test_a_bedrock_colon_is_not_a_backend(self):
        self.assertEqual(
            loop.split_model("us.anthropic.claude-opus-4-5-v1:0"),
            ("claude", "us.anthropic.claude-opus-4-5-v1:0"))
        self.assertEqual(loop.split_model("cursor:grok-4.7-high"),
                         ("cursor", "grok-4.7-high"))

    def test_an_unmetered_role_needs_an_iteration_cap(self):
        models = dict(loop.DEFAULT_MODELS, evaluator="cursor:grok-4.7-high")
        cfg = self.write_goal(models=models, budgets={"max_usd": 10})
        with self.assertRaises(SystemExit):
            loop.validate_goal(cfg)
        cfg = self.write_goal(models=models,
                              budgets={"max_usd": 10, "max_iterations": 9})
        loop.validate_goal(cfg)
        self.assertEqual(loop.backends_in_use(cfg), ["claude", "cursor"])


class TestOtherCliDispatch(DriverCase):
    """8.3.0: the envelope each CLI really printed (cli_contract.sh,
    Cursor 2026.12.01, agy 1.5.21), read as Claude's."""

    CURSOR = json.dumps({"type": "result", "subtype": "success",
                         "is_error": False, "result": "DONE",
                         "usage": {"inputTokens": 14460, "outputTokens": 182,
                                   "cacheReadTokens": 13952,
                                   "cacheWriteTokens": 0}})
    AGY = "\n".join(json.dumps(e) for e in (
        {"event": "init", "init": {"model": "gemini-4-hydrogen-low"}},
        {"event": "step_update", "step_update": {"state": "DONE"}},
        {"event": "result", "result": {"status": "SUCCESS",
                                       "response": "DONE\n",
                                       "usage": {"input_tokens": 10170,
                                                 "output_tokens": 26,
                                                 "cache_read_tokens": 5}}}))

    def stub(self, stdout, seen):
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda cmd, **k: (seen.append((cmd, k.get("input"))) or
                                  types.SimpleNamespace(stdout=stdout,
                                                        stderr="",
                                                        returncode=0)),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))

    def test_results_read_as_claude_envelopes(self):
        out = loop.session_result("agent", self.CURSOR)
        self.assertEqual((out["result"], out["is_error"],
                          out["usage"]["input_tokens"],
                          out["total_cost_usd"]), ("DONE", False, 14460, 0.0))
        out = loop.session_result("agy", self.AGY)
        self.assertEqual((out["result"], out["is_error"],
                          out["usage"]["output_tokens"]),
                         ("DONE\n", False, 26))
        bad = json.dumps({"event": "result", "result": {
            "status": "ERROR", "error": "empty prompt",
            "finished_reason": "error"}})
        out = loop.session_result("agy", bad)
        self.assertTrue(loop.session_errored(out))
        self.assertIn("empty prompt", out["result"])
        self.assertIsNone(loop.session_result("agy", "garbage"))

    def test_cursor_session(self):
        seen = []
        self.stub(self.CURSOR, seen)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        st = {"spent_usd": 1.0}
        self.assertEqual(loop.claude(st, "evaluator", "audit this"), "DONE")
        cmd, stdin = seen[0]
        self.assertEqual(cmd[:2], ["agent", "-p"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "grok-4.7-high")
        self.assertNotIn("--max-budget-usd", cmd)
        self.assertTrue(stdin.startswith("# evaluator"))  # role file leads
        self.assertTrue(stdin.endswith("audit this"))
        self.assertEqual(st["spent_usd"], 1.0)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertIn("unmetered: cursor", done[-1]["detail"])

    def test_agy_session_takes_the_prompt_on_stdin(self):
        seen = []
        self.stub(self.AGY, seen)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="agy:gemini-4-hydrogen-low"))
        self.assertEqual(loop.claude({}, "evaluator", "tail"), "DONE\n")
        cmd, stdin = seen[0]
        self.assertEqual(cmd[0], "agy")
        self.assertNotIn("--mode", cmd)
        msg = json.loads(stdin)
        self.assertEqual(msg["event"], "user")
        self.assertTrue(msg["message"]["content"].endswith("tail"))


class TestHookUnderOtherClis(unittest.TestCase):
    """8.3.0: the one hook, called the way Cursor and agy call it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cdd-via-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def run_hook(self, payload, role="generator", via=None, cwd=None,
                 extra_env=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_PROJECT_DIR", "CURSOR_VERSION")}
        env.update({"CDD_ROLE": role, "CDD_BOUNDARY": "src/"})
        if via != "agy":
            env["CLAUDE_PROJECT_DIR"] = str(self.root)
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, str(HOOK)] + (["--via", via] if via else []),
            env=env, text=True, capture_output=True, cwd=cwd or self.root,
            input=json.dumps(payload))

    def cursor(self, tool, **tin):
        return {"tool_name": tool, "tool_input": tin}

    def agy(self, tool, **args):
        return {"toolCall": {"name": tool, "args": args},
                "workspacePaths": [str(self.root)]}

    def test_cursor(self):
        r = self.run_hook(self.cursor("Shell", command="echo x > Plan.md",
                                      cwd=""), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Delete", file_path=str(
            self.root / "goal.json")), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Write", file_path=str(
            self.root / "src" / "a.py"), content="x"), via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))
        r = self.run_hook(self.cursor("Read", file_path="x"), via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))
        r = self.run_hook(self.cursor("RecordScreen"), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Write", file_path="Plan.md"),
                          role="", via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))

    def test_cursor_reaching_claudes_settings_stands_aside(self):
        """Cursor runs `.claude/settings.json` hooks too, without their
        onFailure; when its own file wires the hook, that call decides."""
        call = self.cursor("Shell", command="echo x > Plan.md")
        env = {"CURSOR_VERSION": "2026.12.01"}
        self.assertEqual(self.run_hook(call, extra_env=env).returncode, 2)
        (self.root / ".cursor").mkdir()
        (self.root / ".cursor" / "hooks.json").write_text(
            json.dumps(loop.HOOK_WIRING["cursor"][1]))
        self.assertEqual(self.run_hook(call, extra_env=env).returncode, 0)

    def test_agy(self):
        def said(r):
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout).get("decision")
        self.assertEqual(said(self.run_hook(self.agy(
            "run_command", CommandLine="echo x > Architecture.md"),
            via="agy")), "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "run_command", CommandLine="git commit -m x"), via="agy")),
            "deny")
        # a relative target under its Cwd is decided there
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "run_command", CommandLine="echo x > notes.txt",
            Cwd="/tmp/cdd-x"), via="agy")))
        self.assertEqual(said(self.run_hook(self.agy(
            "write_file", Path=str(self.root / "Plan.md"), Content="x"),
            via="agy")), "deny")
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "edit_file", Path=str(self.root / "src" / "a.py"),
            Target="a", Replacement="b"), via="agy")))
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "view_file", AbsolutePath="/etc/hostname"), via="agy")))
        # the toy run on 8.3.0: hydrogen reads with `read_file`
        self.assertEqual(said(self.run_hook(self.agy(
            "read_file", path=str(self.root / "Plan.md")), via="agy")),
            "ask")
        self.assertEqual(said(self.run_hook(self.agy(
            "delete_file", path=str(self.root / "goal.json")), via="agy")),
            "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "browser_click_element"), via="agy")), "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "write_file", Content="no path"), via="agy")), "deny")
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "write_file", Path=str(self.root / "Plan.md")), role="",
            via="agy")))
        log = (self.root / "logs" / "denials.log").read_text()
        self.assertIn("Architecture.md", log)

    def test_agy_runs_it_from_the_agents_directory(self):
        (self.root / ".agents").mkdir()
        payload = {"toolCall": {"name": "write_file", "args": {
            "Path": "Plan.md"}}}                     # no workspacePaths
        r = self.run_hook(payload, via="agy", cwd=self.root / ".agents")
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        self.assertTrue((self.root / "logs" / "denials.log").exists())


class TestOtherCliWiring(DriverCase):
    """8.3.0, measured: Cursor ignores `onFailure` in Claude's settings
    (a crashed hook let the write through), and either CLI silently
    skips a hooks file that does not parse."""

    def wire(self, backend, content):
        rel = loop.HOOK_WIRING[backend][0]
        (self.tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / rel).write_text(content if isinstance(content, str)
                                    else json.dumps(content))

    def test_wiring_problems(self):
        for b in ("cursor", "agy"):
            self.assertIn("missing", loop.wiring_problem(b))
            self.wire(b, "{oops")
            self.assertIn("does not parse", loop.wiring_problem(b))
            self.wire(b, loop.HOOK_WIRING[b][1])
            self.assertEqual(loop.wiring_problem(b), "")
        spec = json.loads(json.dumps(loop.HOOK_WIRING["cursor"][1]))
        del spec["hooks"]["preToolUse"][0]["failClosed"]
        self.wire("cursor", spec)
        self.assertIn("failClosed", loop.wiring_problem("cursor"))
        spec = json.loads(json.dumps(loop.HOOK_WIRING["agy"][1]))
        spec["cdd-authority"]["enabled"] = False
        self.wire("agy", spec)
        self.assertIn("no enabled", loop.wiring_problem("agy"))

    def test_the_selftest_passes_as_each_cli_calls_the_hook(self):
        for via in ("", "cursor", "agy"):
            self.assertEqual(loop.hook_selftest(via), "", via)

    def test_machinery_refuses_an_unwired_cli(self):
        self.addCleanup(setattr, loop, "require_backend",
                        loop.require_backend)
        loop.require_backend = lambda b: None
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        with self.assertRaises(SystemExit):
            loop.machinery()
        self.wire("cursor", loop.HOOK_WIRING["cursor"][1])
        loop.machinery()

    def test_init_wires_each_cli_and_points_agents_md_at_claude_md(self):
        for n in ("cli_problem", "backend_problem"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
        loop.cli_problem = lambda: ""
        loop.backend_problem = lambda b: ""
        (self.tmp / "AGENTS.md").write_text("# Ours\n")
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_init(["init", "--yes", "--tools",
                                 "claude,cursor,agy"])
        for b in ("cursor", "agy"):
            self.assertEqual(loop.wiring_problem(b), "", b)
        text = (self.tmp / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# Ours"))
        self.assertEqual(text.count("CLAUDE.md"), 1)



# ======================================================================
# 8.4.0-preview acceptance: one test (at least) per decision of the
# 2026-12-03 north-star discussion, named by its id (A1-A12, D1-D10).
# The world below runs the whole chain offline: every role is a stub
# that writes the files that role writes.
# ======================================================================

FINDINGS_START = """# Findings

## Known

## Ruled out

## Open
- U1 Is acc above zero on this toy? — source: discussion, 2026-12-01

## History
"""


class GoalWorld(DriverCase):
    """A goal, a Findings.md, and stubs for every role."""

    ACC = [0.2, 0.5]                     # what each experiment measures

    def setUp(self):
        super().setUp()
        loop.git_commit = lambda msg: "deadbee"
        loop.FINDINGS.write_text(FINDINGS_START)
        self.goal = {"goal": "raise acc", "human_effort": "inspect 2 files",
                     "budgets": {"max_usd": 100, "max_experiments": 4},
                     "reached": [{"metric": "acc", "op": ">=", "value": 0.4,
                                  "source": "results/best.json"}],
                     "models": dict(loop.DEFAULT_MODELS)}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.prompts = []
        self.script = {}                 # per-role overrides, lists of callables
        loop.claude = self.fake

    def n(self):
        return len((loop.load(loop.GSTATE, {}) or {}).get("experiments", []))

    def write_experiment(self, k, answers="U1", **over):
        c = {"goal": f"measure acc {k}", "type": "modify",
             "answers": answers, "builds_on": [],
             "criteria": [{"metric": "acc", "op": ">=", "value": 0,
                           "source": f"results/e{k}/out.json"}],
             "budgets": {"max_usd": 30, "max_iterations": 6},
             "evaluation_cadence": "per-iteration"}
        if answers == "new":
            c["question"] = f"what does experiment {k} measure?"
        c.update(over)
        loop.EXPERIMENT.write_text(md_contract(
            f"Experiment — {k}", c,
            "## From the direction to this experiment\nDirection: raise acc."
            f" Answers {answers}. If acc >= 0.4 the goal is reached; if not,"
            " this approach is ruled out and the next one is tried.\n\n"))

    def fake(self, st, role, prompt, *a, **k):
        self.prompts.append((role, prompt))
        custom = self.script.get(role)
        if custom:
            out = custom.pop(0)(st, prompt)
            if out is not None:
                return out
        if role == "strategist":
            self.write_experiment(self.n() + 1,
                                  "U1" if self.n() == 0 else "new")
        elif role == "planner":
            c = loop.read_contract(loop.EXPERIMENT)
            src = c["criteria"][0]["source"]
            (self.tmp / "Plan.md").write_text(
                "# Plan\n\n### Phase 1, Step 1: measure\n"
                f"**Output:** {src}\n**Boundary:** {src}\n")
        elif role == "generator":
            c = loop.read_contract(loop.EXPERIMENT)
            acc = self.ACC[min(self.n() - 1, len(self.ACC) - 1)]
            self.results({"metrics": {"acc": acc}}, c["criteria"][0]["source"])
            self.results({"metrics": {"acc": acc}}, "results/best.json")
        elif role == "evaluator":
            self.evaluator(st, prompt)
        return "done"

    def evaluator(self, st, prompt):
        (self.tmp / "Evaluation.md").write_text("audit\n")
        if prompt.startswith("Mode 1"):
            v = {"verdict": "OK"}
        elif prompt.startswith("Mode 4"):
            exp = (loop.load(loop.GSTATE, {}) or {})["experiments"][-1]
            v = {"verdict": "CLOSED", "summary": f"acc measured ({exp['n']})",
                 "findings": {"add": [{"section": "known",
                                       "text": f"acc in experiment {exp['n']}"}],
                              "answer": {"id": exp["answers"],
                                         "status": "answered",
                                         "how": "measured"}}}
        elif prompt.startswith("Mode 5"):
            v = {"verdict": "CONFIRM", "reason": "evidence holds"}
        elif prompt.startswith("Mode 6"):
            v = {"verdict": "REPORTED", "answer": "acc 0.5",
                 "conclusion_audit": "carried by results/best.json",
                 "samples": [{"path": "results/e2/out.json",
                              "why": "the number that decided it"}]}
        else:
            v = {"verdict": "PASS", "reason": "ok", "evidence": ["read it"]}
        loop.VERDICT.write_text(json.dumps(v))

    def run_goal(self):
        g = loop.read_contract(loop.GOAL_MD)
        gs = loop.load_gstate(g)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                loop.run_goal(g, gs)
            except SystemExit:
                pass
        return loop.load(loop.GSTATE, {})

    def kinds(self):
        out = []
        for d in [self.tmp] + list((self.tmp / "journal" / "raw").glob("*")):
            f = d / "events.jsonl"
            if f.exists():
                out += [json.loads(x)["event"] for x in
                        f.read_text().splitlines() if x.strip()]
        return out


class TestPreviewGoalChain(GoalWorld):
    """A5, A3, A2, A7, A8, A12: the chain from a frozen goal to its
    sign-off, with no human between."""

    def test_a5_experiments_chain_until_the_goal_is_reached(self):
        gs = self.run_goal()
        self.assertEqual([e["outcome"] for e in gs["experiments"]],
                         ["done", "done"])
        self.assertEqual(gs["phase"], "awaiting_signoff")
        self.assertEqual(gs["decision"], "reached")
        roles = [r for r, _ in self.prompts]
        self.assertEqual(roles.count("strategist"), 2)

    def test_a4_d3_no_gate_waits_for_a_human(self):
        self.run_goal()
        k = self.kinds()
        self.assertIn("approved", k)
        self.assertNotIn("approval_request", k)

    def test_a2_d5_findings_grow_and_the_unknown_is_answered(self):
        self.run_goal()
        f = loop.findings_read()
        self.assertEqual([i for i, _ in f["known"]], ["K1", "K2"])
        self.assertIn("U1", [i for i, _ in f["history"]])
        self.assertIn("answered", dict(f["history"])["U1"])
        # experiment 2 answered "new": its question became U2, then History
        self.assertIn("U2", [i for i, _ in f["history"]])
        self.assertTrue(all("source: " in rest for _, rest in f["known"]))

    def test_a8_each_experiment_keeps_its_own_spec_in_its_record(self):
        gs = self.run_goal()
        for e in gs["experiments"]:
            raw = self.tmp / "journal" / "raw" / Path(e["record"]).stem
            for f in ("Experiment.md", "Plan.md", "closeout.md"):
                self.assertTrue((raw / f).exists(), f"{raw}/{f}")
        for f in ("Experiment.md", "Plan.md", "loop-state.json"):
            self.assertFalse((self.tmp / f).exists(), f)

    def test_a7_the_final_evaluation_packet_has_its_five_parts(self):
        gs = self.run_goal()
        text = (self.tmp / gs["packet"]).read_text()
        for part in ("## Answer", "Conclusion audit (Evaluator): carried by",
                     "## What Findings learned", "Known +2", "- K1: acc in",
                     "## For you to inspect (human-effort budget: inspect 2 files)",
                     "`results/e2/out.json`", "## The chain of experiments",
                     "## Spend and time", "## Sign-off (yours)"):
            self.assertIn(part, text)

    def test_a7_d10_signoff_in_your_own_words_closes_the_goal(self):
        gs = self.run_goal()
        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            loop.phase_signoff(["signoff", "accept"])         # no words
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_signoff(["signoff", "caveats", "acc only on toy"])
        text = (self.tmp / gs["packet"]).read_text()
        self.assertIn("- Verdict: **caveats**", text)
        self.assertIn("acc only on toy", text)
        self.assertFalse(loop.GOAL_MD.exists())
        self.assertFalse(loop.GSTATE.exists())
        self.assertTrue(loop.findings_read()["reviewed"])

    def test_a5_a_digest_is_sent_after_every_experiment(self):
        self.run_goal()
        self.assertEqual(self.kinds().count("experiment_done"), 2)
        self.assertIn("goal_finished", self.kinds())


class TestPreviewEndings(GoalWorld):
    """A6, D4, D9, D3: how an experiment and a goal end."""

    def test_d9_a_preregistered_outcome_is_answered_not_failed(self):
        self.goal["budgets"]["max_experiments"] = 1
        self.goal.pop("reached")
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))

        def escalate_result(st, prompt):
            if prompt.startswith("Mode 2"):
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE", "reason": "acc below the "
                     "pre-registered bar", "escalation_kind": "result"}))
                return "done"
        self.script["evaluator"] = [lambda st, p: None,     # Mode 1
                                    escalate_result]
        gs = self.run_goal()
        self.assertEqual(gs["experiments"][0]["outcome"], "answered")
        self.assertEqual(gs["decision"], "unreached")        # budget: 1 run
        self.assertIn("max_experiments", gs["decision_reason"])

    def test_the_last_experiment_can_still_answer_the_goal(self):
        """Found by the T2 toy: the budget ended the goal as impossible
        before the Strategist could declare what the last experiment
        showed."""
        self.goal["budgets"]["max_experiments"] = 1
        self.goal.pop("reached")
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))

        def declare(st, prompt):
            self.assertIn("NO experiment is left", prompt)
            loop.STRATEGY.write_text(json.dumps(
                {"decision": "reached", "evidence": "results/e1 answers it"}))
            return "done"
        self.script["strategist"] = [lambda st, p: None, declare]
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "reached")
        self.assertEqual([d["confirmed"] for d in gs["declarations"]], [True])
        self.assertEqual(len(gs["experiments"]), 1)

    def test_a6_d4_impossible_needs_an_evaluator_and_a_rejection_goes_back(self):
        self.goal.pop("reached")
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))

        def declare(st, prompt):
            loop.STRATEGY.write_text(json.dumps(
                {"decision": "impossible", "evidence": "nothing works"}))
            return "done"

        def reject(st, prompt):
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "REJECT", "reason": "U1 was never measured"}))
            return "done"

        def confirm(st, prompt):
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "CONFIRM", "reason": "ruled out"}))
            return "done"
        self.script["strategist"] = [declare, lambda st, p: None, declare]
        self.script["evaluator"] = [reject] + [lambda st, p: None] * 6 + [confirm]
        gs = self.run_goal()
        self.assertEqual([d["confirmed"] for d in gs["declarations"]],
                         [False, True])
        second = [p for r, p in self.prompts if r == "strategist"][1]
        self.assertIn("U1 was never measured", second)
        self.assertEqual(gs["decision"], "impossible")
        self.assertEqual(len(gs["experiments"]), 1)

    def test_d3_a_criteria_concern_ends_the_experiment_and_is_filed(self):
        self.goal["budgets"]["max_experiments"] = 1
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))

        def concern(st, prompt):
            (self.tmp / "Evaluation.md").write_text(
                "CRITERIA CONCERN: acc bar has no probe\n")
            loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return "done"

        def closeout(st, prompt):
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "CLOSED", "summary": "ended on a concern",
                 "findings": {"add": [{"section": "open", "text":
                                       "probe acc before a bar"}],
                              "answer": {"id": "U1", "status": "unanswered",
                                         "how": "the contract was wrong"}}}))
            return "done"
        self.script["evaluator"] = [concern, closeout]
        gs = self.run_goal()
        self.assertEqual(gs["experiments"][0]["outcome"], "ended")
        self.assertIn("CRITERIA CONCERN", gs["experiments"][0]["reason"])
        self.assertNotIn("generator", [r for r, _ in self.prompts])
        f = loop.findings_read()
        self.assertIn("probe acc before a bar", " ".join(t for _, t in f["open"]))
        self.assertIn("unanswered", dict(f["open"])["U1"])

    def test_a6_the_machine_cannot_continue_alerts_and_resumes(self):
        def outage(st, prompt):
            loop.event("network_wait_exhausted", detail="DNS gone 120 min")
            loop.event("escalate", detail="generator: infrastructure",
                       escalation="infrastructure")
            sys.exit(1)
        self.script["generator"] = [outage]
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "experiment")          # resumable
        self.assertIn("machine_stopped", self.kinds())
        self.assertTrue(loop.EXPERIMENT.exists(), "kept for the resume")

    def test_a5_the_goal_budget_ends_the_chain(self):
        self.goal["budgets"] = {"max_usd": 5, "max_experiments": 4}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        loop.save(loop.GSTATE, dict(loop.load_gstate(self.goal),
                                    spent_usd=5.0))
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "unreached")
        self.assertIn("max_usd", gs["decision_reason"])
        self.assertNotIn("strategist", [r for r, _ in self.prompts])

    def test_a3_a_bad_contract_goes_back_three_times_then_alerts(self):
        def bad(st, prompt):
            self.write_experiment(1, answers="U9")          # not Open
            return "done"
        self.script["strategist"] = [bad, bad, bad]
        gs = self.run_goal()
        prompts = [p for r, p in self.prompts if r == "strategist"]
        self.assertEqual(len(prompts), 3)
        self.assertIn("'U9' is not an Open entry", prompts[1])
        self.assertIn("machine_stopped", self.kinds())
        self.assertEqual(gs["experiments"], [])


class TestPreviewContracts(DriverCase):
    """A9, A3, A1, D6: the two contracts and what ties them to Findings."""

    def test_a9_one_contract_block_strictly(self):
        p = self.tmp / "Goal.md"
        p.write_text("# Goal\n")
        self.assertIn("no `## Contract`", loop.contract_error(p))
        p.write_text("## Contract\n```json\n{oops\n```\n")
        self.assertIn("not valid JSON", loop.contract_error(p))
        p.write_text(md_contract("Goal", {"goal": "g"}))
        self.assertEqual(loop.read_contract(p), {"goal": "g"})

    def test_a5_the_goal_contract_needs_budgets_and_every_role(self):
        bad = loop.goal_problems({"goal": "", "budgets": {"max_usd": 5},
                                  "models": {"planner": "opus"}})
        text = " ".join(bad)
        for k in ("goal:", "max_experiments", "models.strategist",
                  "models.planner"):
            self.assertIn(k, text)
        self.assertEqual(loop.goal_problems(
            {"goal": "g", "budgets": {"max_usd": 5, "max_experiments": 2},
             "models": dict(loop.DEFAULT_MODELS)}), [])

    def test_a3_the_experiment_names_a_live_unknown_and_its_outcomes(self):
        f = {"known": [("K1", "x")], "ruled_out": [], "open": [("U1", "q")],
             "history": [("K0", "old")]}
        ok = loop.experiment_problems(
            "## From the direction to this experiment\n" + "x" * 60 + "\n",
            {"answers": "U1", "builds_on": ["K1"]}, f)
        self.assertEqual(ok, [])
        bad = " ".join(loop.experiment_problems(
            "# nothing", {"answers": "U7", "builds_on": ["K0"]}, f))
        for k in ("From the direction", "'U7' is not an Open entry",
                  "K0 not in Findings.md"):
            self.assertIn(k, bad)
        self.assertIn('"question"', " ".join(loop.experiment_problems(
            "## From the direction to this experiment\n" + "x" * 60,
            {"answers": "new"}, f)))

    def test_d6_models_come_from_the_goal_and_budgets_are_clamped(self):
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    planner="claude-sonnet-5-5"),
                        budgets={"max_usd": 50, "max_iterations": 9})
        loop.save(loop.GSTATE, {"kind": "goal", "caps": {"max_usd": 12.5}})
        cfg = loop.experiment_cfg()
        self.assertEqual(cfg["budgets"]["max_usd"], 12.5)
        self.assertEqual(cfg["models"]["planner"], "claude-sonnet-5-5")

    def test_the_goals_max_iterations_caps_each_experiment(self):
        """preview.3: Goal.md's max_iterations was read nowhere."""
        self.write_goal(budgets={"max_usd": 50, "max_iterations": 30})
        gs = {"kind": "goal", "spent_usd": 0.0, "gpu_hours": 0.0,
              "experiments": []}
        loop.begin_experiment({"budgets": {"max_usd": 10,
                                           "max_iterations": 7}}, gs)
        self.assertEqual(gs["caps"]["max_iterations"], 7)
        self.assertEqual(loop.experiment_cfg()["budgets"]["max_iterations"], 7)

    def test_a1_the_planner_may_not_edit_the_direction(self):
        self.assertEqual(TestHook().call("planner", "Write",
                                         {"file_path": "/repo/Concept.md"}),
                         HookCaller.DENY)


class TestPreviewFindings(DriverCase):
    """A2, D5, D7: Findings.md is the driver's to write, in one shape."""

    def test_d7_the_file_round_trips_with_english_sections(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        f = loop.findings_read()
        self.assertEqual(f["open"][0][0], "U1")
        loop.findings_write(f)
        text = loop.FINDINGS.read_text()
        for h in ("## Known", "## Ruled out", "## Open", "## History"):
            self.assertIn(h, text)

    def test_a2_ruled_out_is_never_moved_and_ids_are_permanent(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        done = loop.apply_findings(
            {"add": [{"section": "ruled_out", "text": "RLVR alone"},
                     {"section": "known", "text": "template gap"}],
             "answer": {"id": "U1", "status": "answered", "how": "yes"}},
            "rec1")
        self.assertEqual(done, ["+X1", "+K1", "U1 answered"])
        done = loop.apply_findings({"supersede": [{"id": "X1", "why": "?"},
                                                  {"id": "K1", "why": "new"}],
                                    "add": [{"section": "known",
                                             "text": "template gap v2"}]},
                                   "rec2")
        f = loop.findings_read()
        self.assertEqual([i for i, _ in f["ruled_out"]], ["X1"])
        self.assertIn("(skipped X1: not Known/Open)", done)
        self.assertEqual([i for i, _ in f["known"]], ["K2"])  # never reuses K1
        self.assertEqual(loop.apply_findings(None, "r"), ["(no findings draft)"])

    def test_a2_backlog_lines_become_open_entries_once(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        f = loop.findings_read()
        self.assertTrue(loop.findings_add(f, "open", "tests too slow", "r"))
        self.assertEqual(loop.findings_add(f, "open", "tests too slow", "r"),
                         "")

    def test_the_front_discussion_reads_what_is_new(self):
        loop.FINDINGS.write_text(FINDINGS_START.replace(
            "## Known\n", "Last reviewed: 2026-12-02\n\n## Known\n"
            "- K1 fresh — source: e1, 2026-12-03\n"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop.phase_findings(["findings"])
        self.assertIn("K1 fresh", out.getvalue())
        self.assertNotIn("U1", out.getvalue())          # older than review
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_findings(["findings", "add", "open", "is it fast?"])
        self.assertIn("U2 is it fast?", loop.FINDINGS.read_text())

    def test_an_entry_names_the_record_it_came_from(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        argv, sys.argv = sys.argv, ["loop.py", "findings", "add", "known",
                                    "acc 0.4", "--source", "journal/a.md"]
        self.addCleanup(setattr, sys, "argv", argv)

        class Quiet(io.StringIO):
            def reconfigure(self, **_kw):     # main() line-buffers stdout
                pass
        with contextlib.redirect_stdout(Quiet()):
            loop.main()
        self.assertIn("acc 0.4 — source: journal/a.md",
                      loop.FINDINGS.read_text())

    def test_init_writes_an_empty_one_once(self):
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_findings(["findings", "init"])
        self.assertIn("## Ruled out", loop.FINDINGS.read_text())
        loop.FINDINGS.write_text(FINDINGS_START)
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_findings(["findings", "init"])
        self.assertEqual(loop.FINDINGS.read_text(), FINDINGS_START)


class TestPreviewClassify(DriverCase):
    """D9: the outcome of an experiment, from what its run emitted."""

    def outcome(self, st, *events):
        for e in events:
            loop.event(e[0], **e[1])
        return loop.classify(st, 0)[0]

    def test_d9_mapping(self):
        self.assertEqual(self.outcome({"phase": "done"}), "done")
        loop.EVENTS.unlink(missing_ok=True)
        self.assertEqual(self.outcome({}, ("escalate", {"detail": "x",
                         "escalation": "result"})), "answered")
        loop.EVENTS.unlink(missing_ok=True)
        self.assertEqual(self.outcome({}, ("escalate", {"detail": "x",
                         "escalation": "infrastructure"})), "machine")
        loop.EVENTS.unlink(missing_ok=True)
        self.assertEqual(self.outcome({}, ("escalate", {"detail": "x",
                         "escalation": "defect"})), "ended")
        loop.EVENTS.unlink(missing_ok=True)
        self.assertEqual(self.outcome({}, ("paused", {"detail": "x"})),
                         "paused")

    def test_d9_only_this_runs_events_count(self):
        loop.event("escalate", detail="old one", escalation="defect")
        n = len(loop.EVENTS.read_text().splitlines())
        loop.event("experiment_passed", detail="ok")
        self.assertEqual(loop.classify({"phase": "done"}, n)[0], "done")


class TestPreviewConstraintsReachTheGenerator(GoalWorld):
    """Found by the T2 toy: the goal's constraints never reached the
    Generator, which broke one and ended its experiment."""

    def test_every_generator_dispatch_carries_them(self):
        loop.GOAL_MD.write_text(md_contract(
            "Goal", self.goal,
            "## Constraints\nNever read bench/train.py's source.\n\n"))
        self.run_goal()
        gen = [p for r, p in self.prompts if r == "generator"]
        self.assertTrue(gen)
        self.assertTrue(all("Never read bench/train.py's source." in p
                            for p in gen))


class TestPreviewGate(DriverCase):
    """D3: a gate clears itself only on an OK review with no concern."""

    def test_d3(self):
        self.assertTrue(loop.auto_gate({"contract": "OK after 0"}, "plan"))
        self.assertFalse(loop.auto_gate({"contract": "NOT completed"}, "plan"))
        (self.tmp / "Evaluation.md").write_text("OPEN ASSUMPTION: 2 — x\n")
        self.assertFalse(loop.auto_gate({"contract": "OK"}, "replan"))
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertEqual(esc[-1]["escalation"], "defect")


class TestPreviewHook(HookCaller, unittest.TestCase):
    """A11 S3, A5: the hook's preview rules."""

    def test_strategist_writes_only_its_contract(self):
        self.assertEqual(self.call("strategist", "Write",
                                   {"file_path": "/repo/Experiment.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("strategist", "Write",
                                   {"file_path": "/repo/strategy.json"}),
                         self.ALLOW)
        for f in ("Plan.md", "Findings.md", "src/a.py", "Goal.md"):
            self.assertEqual(self.call("strategist", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_the_contract_and_findings_are_closed_to_other_roles(self):
        for role in ("planner", "generator", "evaluator"):
            for f in ("Experiment.md", "Findings.md", "goal-state.json"):
                self.assertEqual(self.call(role, "Write",
                                           {"file_path": f"/repo/{f}"}),
                                 self.DENY, f"{role} {f}")

    def test_s3_a_logged_write_leaves_a_record(self):
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "src/a.py", "CLAUDE_PROJECT_DIR": root}
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                capture_output=True, cwd=root,
                input=json.dumps({"tool_name": "Bash", "tool_input": {
                    "command": "echo x > src/b.py"}}))
            self.assertEqual(r.returncode, 0)
            log = Path(root, "logs", "bash-writes.log").read_text()
            self.assertIn("src/b.py", log)
            self.assertFalse(Path(root, "logs", "denials.log").exists())

    def test_a11_the_monitor_role_is_gone(self):
        self.assertEqual(self.call("monitor", "Write",
                                   {"file_path": "/repo/logs/x.log"}),
                         self.DENY)


class TestPreview2(GoalWorld):
    """preview.2: what the three live toy runs asked for."""

    def test_1b_the_first_plan_waits_for_the_user_then_resumes(self):
        self.goal["human_gate"] = "first-plan"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "experiment")
        self.assertIn("human_gate", self.kinds())
        self.assertNotIn("generator", [r for r, _ in self.prompts])
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_human(["approve"])
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "reached")
        self.assertIn("generator", [r for r, _ in self.prompts])

    def test_1b_a_rejected_plan_ends_the_experiment_and_the_chain_goes_on(self):
        self.goal["human_gate"] = "first-plan"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.run_goal()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_human(["reject", "touches", "production"])
        gs = self.run_goal()
        self.assertEqual(gs["experiments"][0]["outcome"], "ended")
        self.assertIn("rejected the first plan: touches production",
                      gs["experiments"][0]["reason"])
        self.assertEqual(gs["decision"], "reached")     # experiment 2 got there

    def test_2_start_needs_a_review_of_this_goal(self):
        self.assertIn("not been reviewed", loop.goal_review_problem())

        def review(st, prompt):
            self.assertTrue(prompt.startswith("Mode 0"))
            (self.tmp / "Evaluation.md").write_text("review\n")
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "REVISE", "blockers": [{
                    "check": "C4", "claim": "lr has no sign",
                    "consequence": "the chain could end reached on a "
                                   "negative lr",
                    "fix": "lr > 0", "quote": {"file": "ref.md",
                                               "text": "lr may be negative"}}]}))
            return "done"
        (self.tmp / "ref.md").write_text("the harness: lr may be negative\n")
        self.script["evaluator"] = [review, review]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_review_goal(["review-goal"])
        self.assertIn("lr has no sign", out.getvalue())
        self.assertIn("G1", loop.goal_review_problem())
        self.assertTrue((self.tmp / "logs" / "goal-review.md").exists())
        self.assertFalse((self.tmp / "Evaluation.md").exists())
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_review_goal(["review-goal", "--accept",
                                    "a toy: negative lr is fine"])
        self.assertEqual(loop.goal_review_problem(), "")
        loop.GOAL_MD.write_text(loop.GOAL_MD.read_text() + "\nedited\n")
        self.assertIn("not been reviewed", loop.goal_review_problem())

    def test_3_the_strategist_is_told_what_an_experiment_costs(self):
        self.ACC = [0.2, 0.2, 0.5]
        self.run_goal()
        second = [p for r, p in self.prompts if r == "strategist"][1]
        self.assertIn("cost $", second)
        self.assertIn("cover the whole range in ONE experiment", second)

    def test_4_a_finding_is_one_line_and_a_big_file_warns(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        f = loop.findings_read()
        loop.findings_add(f, "known", "word " * 300, "r")
        self.assertLessEqual(len(f["known"][0][1].split(" — source:")[0]),
                             loop.FINDING_MAX)
        self.addCleanup(setattr, loop, "FINDINGS_WARN_WORDS",
                        loop.FINDINGS_WARN_WORDS)
        loop.FINDINGS_WARN_WORDS = 10
        self.run_goal()
        self.assertIn("core_doc_oversize", self.kinds())

    def test_the_goal_contract_checks_the_new_keys(self):
        bad = " ".join(loop.goal_problems(dict(
            self.goal, forbid_read="bench/train.py", human_gate="always")))
        self.assertIn("forbid_read", bad)
        self.assertIn("human_gate", bad)


class TestPreview2Forbid(HookCaller, unittest.TestCase):
    """1a: Goal.md's forbid_read / forbid_text, as the hook enforces them."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        Path(self.root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_read": ["bench/train.py"],
            "forbid_text": ["api.openai.com"]}))

    def decide(self, tool, tin, role="generator"):
        env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": self.root}
        r = subprocess.run([sys.executable, str(HOOK)], env=env, text=True,
                           capture_output=True, cwd=self.root,
                           input=json.dumps({"tool_name": tool,
                                             "tool_input": tin}))
        return r.returncode

    def test_reading_is_denied_running_is_not(self):
        D, A = self.DENY, self.ALLOW
        for tool, tin, want in (
                ("Read", {"file_path": f"{self.root}/bench/train.py"}, D),
                ("Grep", {"pattern": "loss", "path": "bench"}, D),
                ("Glob", {"pattern": "bench/*.py"}, A),
                ("Bash", {"command": "cat bench/*.py"}, D),
                ("Bash", {"command": "grep -rn loss bench/"}, D),
                ("Bash", {"command": "git show HEAD:bench/train.py"}, D),
                ("Bash", {"command": "python3 bench/train.py --config c"}, A),
                ("Bash", {"command": 'grep -n "bench/train.py" README.md'}, A),
                ("Bash", {"command": "cat bench/report.py"}, A),
                ("Bash", {"command": "curl https://api.openai.com/v1"}, D),
                ("Grep", {"pattern": "loss"}, D),             # whole tree
                ("Bash", {"command": "grep -rn loss ."}, D),
                ("Grep", {"pattern": "loss", "path": "src"}, A),
                ("Bash", {"command": "git diff --stat HEAD -- bench"}, A),
                ("Bash", {"command": "git log --format=%h -- bench"}, A),
                ("Bash", {"command": "git log -p -- bench"}, D),
                ("Bash", {"command": "git diff HEAD -- bench"}, D),
                ("Grep", {"pattern": "", "glob": "**/Goal.md"}, A),
                ("Grep", {"pattern": "x", "glob": "*.md", "path": "bench"}, A),
                ("Grep", {"pattern": "x", "glob": "**/*.py"}, D),
                ("Grep", {"pattern": "x", "glob": "*.{py,md}"}, D),
                ("Grep", {"pattern": "", "glob": "**/{Goal.md,Concept.md}"}, A),
                ("Grep", {"pattern": "x", "glob": "bench/{train,eval}.py"}, D),
                ("Grep", {"pattern": "x", "glob": "*.{md"}, D),
                ("Grep", {"pattern": "x", "target_directory": "src"}, A),
                ("Grep", {"pattern": "x", "where": self.root + "/src/a.py"}, A),
                ("Grep", {"pattern": "x", "where": self.root + "/bench"}, D),
                ("Grep", {"pattern": "x", "glob": "*.py", "path": "bench"}, D),
                ("Read", {"file_path": "journal/traces/s.jsonl"}, D),
                ("Read", {"file_path": "bench/train.py/x"}, D),
                ("Grep", {"pattern": "x", "path": self.root}, D),
                ("Grep", {"pattern": "x", "path": self.root + "/"}, D),
                ("Bash", {"command": "grep -r lr journal/traces"}, D)):
            self.assertEqual(self.decide(tool, tin), want, f"{tool} {tin}")

    def test_a_search_reads_only_what_is_under_it_and_its_glob_matches(self):
        """The preview.3 panel toy: a Cursor Grep of `.claude` filtered to
        *.md/*.py was denied for a forbidden .sh under it; one of
        `.claude/hooks` for `*.py` was denied for bench/train.py."""
        Path(self.root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_read": ["bench/train.py",
                                         ".claude/driver/t.sh"]}))
        traces = Path(self.root, "journal", "traces")
        traces.mkdir(parents=True)
        (traces / "s.jsonl").write_text("{}")
        D, A, r = self.DENY, self.ALLOW, self.root
        for tin, want in (
                ({"pattern": "x", "file_path": f"{r}/.claude",
                  "glob": "**/*.{md,py}"}, A),
                ({"pattern": "x", "file_path": f"{r}/.claude/hooks",
                  "glob": "*.py"}, A),
                ({"pattern": "x", "file_path": f"{r}/.claude",
                  "glob": "*.sh"}, D),
                ({"pattern": "x", "file_path": f"{r}/.claude"}, D),
                ({"pattern": "x", "glob": "**/*.jsonl"}, D),   # the traces
                ({"pattern": "x", "glob": "**/Goal.md"}, A),
                ({"pattern": "x", "path": "journal", "glob": "*.md"}, A)):
            self.assertEqual(self.decide("Grep", tin), want, str(tin))

    def test_the_full_record_keeps_a_long_denied_command_whole(self):
        """preview.4 live: the denied part of a 2 KB audit command was
        past the 600-character cut, in the full record too."""
        cmd = "echo " + "x" * 2000 + "; cat bench/train.py # THE-END"
        self.assertEqual(self.decide("Bash", {"command": cmd}), self.DENY)
        full = list(Path(self.root, "logs", "denials").glob("*.txt"))
        self.assertTrue(full)
        self.assertIn("THE-END", full[0].read_text())

    def test_it_binds_every_role(self):
        for role in ("strategist", "planner", "evaluator"):
            self.assertEqual(self.decide("Bash", {"command": "head "
                                                  "bench/train.py"}, role),
                             self.DENY, role)


class TestPreview2FromTheGoalReview(GoalWorld):
    """What the first live goal review found in the framework itself."""

    def test_read_and_grep_reach_the_hook_in_the_shipped_settings(self):
        shipped = json.loads((HERE.parent / "settings.json").read_text())
        m = shipped["hooks"]["PreToolUse"][0]["matcher"]
        for tool in ("Read", "Grep", "Bash", "Write"):
            self.assertTrue(re.fullmatch(m, tool), tool)

    def test_machinery_refuses_forbid_read_the_matcher_cannot_see(self):
        self.goal["forbid_read"] = ["bench/train.py"]
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        s = json.loads(loop.SETTINGS.read_text())
        s["hooks"]["PreToolUse"][0]["matcher"] = \
            "Bash|Write|Edit|MultiEdit|NotebookEdit"      # the 8.3 matcher
        loop.SETTINGS.write_text(json.dumps(s))
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.machinery()
        self.assertIn("Read, Grep never reach the hook", err.getvalue())
        s = json.loads(loop.SETTINGS.read_text())
        s["hooks"]["PreToolUse"][0]["matcher"] = "Bash|Write|Read|Grep"
        loop.SETTINGS.write_text(json.dumps(s))
        with contextlib.redirect_stdout(io.StringIO()):
            loop.machinery()

    def test_the_goals_runtime_cap_ends_it(self):
        self.goal["budgets"]["max_wall_hours"] = 1
        gs = dict(loop.load_gstate(self.goal), run_hours=1.5, run_epoch=None)
        self.assertIn("max_wall_hours", loop.goal_out_of_budget(self.goal, gs))


class TestPreview2ForbidWrite(HookCaller, unittest.TestCase):

    def test_a_listed_path_is_denied_not_logged(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        Path(root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_write": ["bench/train.py", "configs/*"]}))

        def decide(tool, tin):
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "configs/,src/",
                   "CLAUDE_PROJECT_DIR": root}
            return subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True, cwd=root,
                capture_output=True, input=json.dumps(
                    {"tool_name": tool, "tool_input": tin})).returncode
        self.assertEqual(decide("Bash", {"command": "echo x >> bench/train.py"}),
                         self.DENY)                  # was only logged (S3)
        self.assertEqual(decide("Write", {"file_path":
                                          f"{root}/configs/base.json"}),
                         self.DENY)                  # inside the Boundary
        self.assertEqual(decide("Write", {"file_path": f"{root}/src/a.py"}),
                         self.ALLOW)


class TestManifestShipsWhatIsTracked(DriverCase):
    """A git-ignored file the CLI leaves under .claude/ is not a template."""

    def test_an_untracked_file_is_not_in_the_manifest(self):
        loop.sh("git init -q . && git config user.email t@t && "
                "git config user.name t")
        (self.tmp / "CLAUDE.md").write_text("# CDD 9.9\n")
        loop.sh("git add CLAUDE.md .claude && git commit -qm x")
        (self.tmp / ".claude" / "scheduled_tasks.lock").write_text("{}")
        m = loop.load(loop.write_manifest(), {})
        self.assertIn(".claude/hooks/enforce_authority.py", m["files"])
        self.assertNotIn(".claude/scheduled_tasks.lock", m["files"])


# ---------- preview.3: milestone audits, a panel of evaluators -------------

class TestPreview3Milestone(DriverCase):
    """P1: under `milestone` (the new default) a ticket nothing depends on
    yet is audited at the next milestone, which covers it."""

    def drive(self, plan_text):
        cfg = self.write_goal(evaluation_cadence="milestone")
        (self.tmp / "Plan.md").write_text(plan_text)
        self.results({"metrics": {"acc": 0.5}})
        loop.git_commit = lambda msg: "abc1234"
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "STATUS: pass"
        loop.claude = fake
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0,
              "criteria_green": ["acc@results/out.json"],
              "started_epoch": loop.time.time()}
        loop.phase_iterate(cfg, st)
        return calls, st

    def audits(self, calls):
        return [p for r, p in calls if r == "evaluator"
                and "Mode 2" in p and "FINAL" not in p]

    def test_a_setup_ticket_waits_for_the_milestone_which_covers_it(self):
        calls, st = self.drive(PLAN)
        a = self.audits(calls)
        self.assertEqual(len(a), 1)
        self.assertIn("Phase 1, Step 2", a[0])
        self.assertIn("without their own audit: Phase 1, Step 1", a[0])
        self.assertEqual(st.get("unaudited"), [])
        self.assertIn("deferred", self.ledger()[0]["reason"])

    def test_audit_required_is_a_milestone(self):
        plan = PLAN.replace("**Boundary:** src/\n",
                            "**Boundary:** src/\n**Audit:** required\n", 1)
        self.assertEqual(len(self.audits(self.drive(plan)[0])), 2)

    def test_the_ticket_before_a_trial_is_a_milestone(self):
        cfg = self.write_goal()
        todo = [("A", "a", "### A\n**Boundary:** src/\n"),
                ("B", "b", "### B\n**Trial:** python3 run.py\n")]
        self.assertTrue(loop.milestone_ticket(cfg, "", todo, "A", todo[0][2]))
        todo[1] = ("B", "b", "### B\n**Boundary:** src/\n")
        self.assertFalse(loop.milestone_ticket(cfg, "", todo, "A", todo[0][2]))


def member(model, verdict, checked=(), evaluation=""):
    return {"model": model, "verdict": verdict, "evaluation": evaluation,
            "checked": list(checked)}


class TestPreview3PanelRules(DriverCase):
    """P3/P4/P6: the driver's whole judgement of a panel."""

    Q = {"claim": "the bar is wrong", "quote": {"file": "x", "text": "y" * 8}}

    def test_a_verified_blocker_blocks(self):
        v, _t, split = loop.panel_combine("contract", [
            member("a", {"verdict": "OK"}),
            member("b", {"verdict": "REVISE"}, [(self.Q, "")]),
            member("c", {"verdict": "OK"})])
        self.assertEqual(v["verdict"], "REVISE")
        self.assertIn("the bar is wrong", v["reason"])
        self.assertTrue(split)

    def test_an_unverified_blocker_is_advice(self):
        v, text, _s = loop.panel_combine("contract", [
            member("a", {"verdict": "OK"}),
            member("b", {"verdict": "REVISE", "reason": "I dislike it"},
                   [(self.Q, "quote not found in x")])])
        self.assertEqual(v["verdict"], "OK")
        self.assertIn("I dislike it", v["carry"][0])
        self.assertIn("NOT verified", text)

    def test_first_green_takes_the_most_severe_verified_word(self):
        v, _t, _s = loop.panel_combine("first_green", [
            member("a", {"verdict": "RETRY"}, [(self.Q, "")]),
            member("b", {"verdict": "REPLAN"}, [(self.Q, "")])])
        self.assertEqual(v["verdict"], "REPLAN")

    def test_declaration_majority_and_dissent(self):
        v, _t, split = loop.panel_combine("declaration", [
            member("a", {"verdict": "CONFIRM", "reason": "carried"}),
            member("b", {"verdict": "CONFIRM", "reason": "fine"}),
            member("c", {"verdict": "REJECT", "reason": "negative lr"})])
        self.assertEqual(v["verdict"], "CONFIRM")
        self.assertIn("2/3", v["reason"])
        self.assertIn("c: negative lr", v["reason"])
        self.assertTrue(split)

    def test_a_tie_is_not_a_confirmation(self):
        v, _t, _s = loop.panel_combine("declaration", [
            member("a", {"verdict": "CONFIRM"}),
            member("b", {"verdict": "REJECT", "reason": "no"})])
        self.assertEqual(v["verdict"], "REJECT")
        self.assertIn("tie", v["reason"])

    def test_conclusion_shows_every_audit(self):
        v, text, split = loop.panel_combine("conclusion", [
            member("a", {"verdict": "REPORTED", "answer": "yes",
                         "conclusion_audit": "holds",
                         "samples": [{"path": "p1"}, {"path": "p2"}]}),
            member("b", {"verdict": "REPORTED", "answer": "no",
                         "conclusion_audit": "overclaims",
                         "samples": [{"path": "p1"}, {"path": "p3"}]})])
        self.assertEqual(v["answer"], "yes")
        self.assertIn("[a] holds", v["conclusion_audit"])
        self.assertIn("[b] overclaims", v["conclusion_audit"])
        self.assertEqual([x["path"] for x in v["samples"]], ["p1", "p2"])
        self.assertFalse(split)          # prose never matches; words do
        self.assertIn("answer [b]: no", text)

    def test_one_valid_member_is_the_old_single_evaluator_disclosed(self):
        v, _t, _s = loop.panel_combine("contract", [
            member("a", None), member("b", {"verdict": "REVISE",
                                            "reason": "r"})])
        self.assertEqual(v["verdict"], "REVISE")
        self.assertIn("degraded", v["reason"])
        self.assertIsNone(loop.panel_combine("contract", [
            member("a", None), member("b", None)])[0])


class TestPreview3Evidence(DriverCase):
    """P4: the driver re-checks a blocker's evidence itself."""

    def test_a_quote_must_be_in_the_file(self):
        (self.tmp / "Plan.md").write_text("Deadline: 3 min for 400 pages\n")
        ok = {"quote": {"file": "Plan.md", "text": "3 min for 400 pages"}}
        self.assertEqual(loop.verify_blocker(ok, self.tmp), "")
        bad = {"quote": {"file": "Plan.md", "text": "30 min for 400 pages"}}
        self.assertIn("not found", loop.verify_blocker(bad, self.tmp))
        out = {"quote": {"file": "../../etc/passwd", "text": "root:x:0:0"}}
        self.assertIn("outside", loop.verify_blocker(out, self.tmp))

    def test_a_command_must_reproduce(self):
        self.assertEqual(loop.verify_blocker(
            {"cmd": "echo 7 failed", "expect": "7 failed"}, self.tmp), "")
        self.assertIn("does not contain", loop.verify_blocker(
            {"cmd": "echo 0 failed", "expect": "7 failed"}, self.tmp))
        self.assertIn("no quote", loop.verify_blocker(
            {"claim": "it is wrong"}, self.tmp))

    def test_a_quote_of_the_text_under_review_is_not_evidence(self):
        (self.tmp / "Goal.md").write_text("lr in the range, unbounded\n")
        b = {"quote": {"file": "Goal.md", "text": "lr in the range"}}
        self.assertEqual(loop.verify_blocker(b, self.tmp), "")
        self.assertIn("under review", loop.verify_blocker(
            b, self.tmp, loop.PANEL_REVIEWED["goal"]))

    def test_a_command_the_hook_denies_is_not_evidence(self):
        self.assertIn("hook denies", loop.verify_blocker(
            {"cmd": "git commit -qm x", "expect": "x"}, self.tmp))


class TestPreview4GoalReview(GoalWorld):
    """G1-G5: the goal review converges -- fixed checks, a consequence,
    ids the user accepts, later rounds on the change only, <= 5
    questions."""

    def setUp(self):
        super().setUp()
        (self.tmp / "ref.md").write_text("the harness: lr may be negative; "
                                         "a run can abort at step 3\n")
        self.seen = []

    def reviewer(self, blockers=(), questions=(), advice=()):
        def review(st, prompt):
            self.seen.append(prompt)
            (self.tmp / "Evaluation.md").write_text("review\n")
            loop.VERDICT.write_text(json.dumps({
                "verdict": "REVISE" if blockers else "OK",
                "blockers": list(blockers), "questions": list(questions),
                "advice": list(advice)}))
            return "done"
        return review

    @staticmethod
    def blocker(claim, check="C3", text="a run can abort at step 3",
                file="ref.md", **k):
        return {"check": check, "claim": claim, "fix": "say so",
                "consequence": "the chain could end impossible while it is "
                               "not", "quote": {"file": file, "text": text},
                **k}

    def review(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_review_goal(["review-goal", *argv])
        return out.getvalue()

    def rec(self):
        return json.loads((self.tmp / loop.GOAL_REVIEW).read_text())

    def edit(self, line):
        loop.GOAL_MD.write_text(loop.GOAL_MD.read_text() + f"\n{line}\n")

    def test_g2_g3_a_blocker_names_a_check_a_consequence_and_evidence(self):
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("abort leaves no ending"),
            self.blocker("no check", check=""),
            dict(self.blocker("no consequence"), consequence="unclear"),
            self.blocker("quotes the goal", file="Goal.md", text="goal"),
            self.blocker("misquotes", text="not in the file at all")],
            questions=[f"q{i}" for i in range(7)])]
        out = self.review()
        r = self.rec()
        self.assertEqual([(x["id"], x["claim"]) for x in r["items"]],
                         [("G1", "abort leaves no ending")])
        self.assertEqual(r["verdict"], "REVISE")
        self.assertEqual(len(r["advice"]), 4)
        self.assertEqual(r["questions"], ["q0", "q1", "q2", "q3", "q4"])
        self.assertIn("Questions for you", out)
        self.assertIn("if left: the chain could end impossible", out)
        self.assertIn("C1:", self.seen[0])
        self.assertIn("git log -p", self.seen[0])          # known limits
        self.assertIn("G1", loop.goal_review_problem())

    def test_g1_the_user_accepts_an_item_with_a_reason(self):
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("a"), self.blocker("b")])]
        self.review()
        out = self.review("--accept", "G1", "a toy: aborts are rare")
        self.assertIn("accepted G1", out)
        self.assertIn("G2", loop.goal_review_problem())
        self.review("--accept", "g2", "also fine")
        self.assertEqual(loop.goal_review_problem(), "")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.review("--accept", "G9", "no such")

    def test_g1_an_item_may_be_accepted_after_the_goal_was_edited(self):
        """preview.4 live: fix one item in Goal.md, accept another, then
        review again -- the acceptance is of the item, not the text."""
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("a"), self.blocker("b")])]
        self.review()
        self.edit("fixes G1")
        self.review("--accept", "G2", "my call")
        self.assertEqual(self.rec()["items"][1]["status"], "accepted")
        self.assertIn("not been reviewed", loop.goal_review_problem())
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.review("--accept", "the whole thing")     # needs a review

    def test_g4_a_later_round_reviews_the_change_and_the_open_items(self):
        self.script["evaluator"] = [
            self.reviewer(blockers=[self.blocker("a"), self.blocker("b")]),
            self.reviewer(blockers=[self.blocker("a still", reopens="G1"),
                                    self.blocker("new hole")]),
            self.reviewer()]
        self.review()
        self.review("--accept", "G2", "my call")
        self.edit("edited for G1")
        self.review()
        self.assertIn("round 2", self.seen[1])
        self.assertIn("+edited for G1", self.seen[1])
        self.assertIn("G2 [C3] accepted -- the user: my call", self.seen[1])
        r = self.rec()
        self.assertEqual({x["id"]: x["status"] for x in r["items"]},
                         {"G1": "open", "G2": "accepted", "G3": "open"})
        self.edit("edited again")
        out = self.review()
        r = self.rec()
        self.assertEqual({x["id"]: x["status"] for x in r["items"]},
                         {"G1": "fixed", "G2": "accepted", "G3": "fixed"})
        self.assertEqual(r["verdict"], "OK")
        self.assertIn("Fixed since round 2: G1, G3", out)
        self.assertEqual(loop.goal_review_problem(), "")

    def test_g4_an_unchanged_goal_is_not_reviewed_again(self):
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("a")])]
        self.review()
        out = self.review()
        self.assertEqual(len(self.seen), 1)
        self.assertIn("unchanged since review round 1", out)

    def test_g1_re_raising_an_accepted_item_does_not_block(self):
        self.script["evaluator"] = [
            self.reviewer(blockers=[self.blocker("a")]),
            self.reviewer(blockers=[self.blocker("a again", reopens="G1")])]
        self.review()
        self.review("--accept", "G1", "decided")
        self.edit("x")
        self.review()
        self.assertEqual(self.rec()["verdict"], "OK")
        self.assertTrue(any("you accepted it" in a
                            for a in self.rec()["advice"]))

    def test_the_final_evaluation_names_what_the_user_accepted(self):
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("aborts leave no ending")])]
        self.review()
        self.review("--accept", "G1", "a toy: aborts are rare")
        self.script.pop("evaluator")
        self.run_goal()
        packet = next((self.tmp / "journal").glob("goal-*.md")).read_text()
        self.assertIn("left standing, by your decision", packet)
        self.assertIn("G1 [C3] aborts leave no ending -- you: a toy: "
                      "aborts are rare", packet)

    def test_a_panel_merges_questions_and_vouches_for_its_blockers(self):
        good = self.blocker("x")
        v, _t, _s = loop.panel_combine("goal", [
            member("a", {"verdict": "REVISE", "blockers": [good],
                         "questions": ["a1", "a2", "a3"]},
                   checked=[(good, "")]),
            member("b", {"verdict": "OK", "questions": ["b1", "b2", "b3"],
                         "advice": ["wording"]})])
        self.assertEqual(v["questions"], ["a1", "b1", "a2", "b2", "a3"])
        self.assertEqual(v["_verified"][0]["model"], "a")
        self.assertIn("b: wording", v["advice"])
        v, _t, _s = loop.panel_combine("goal", [
            member("a", {"verdict": "OK", "_verified": [good]}),
            member("b", None)])
        self.assertNotIn("_verified", v)       # a member cannot vouch


class TestPreview3PanelRun(DriverCase):
    """P2/P5/P6: blind, parallel, each in its own snapshot; one
    verdict.json comes back; the snapshots are gone."""

    PANEL = ["claude-opus-5-5", "cursor:grok-4.7-high", "agy:gemini-x"]

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.email t@t && "
                "git config user.name t")
        (self.tmp / ".gitignore").write_text("logs/\nresults/\n")
        (self.tmp / "Plan.md").write_text("the plan\n")
        loop.sh("git add -A && git commit -qm base")
        (self.tmp / "Plan.md").write_text("the plan, revised, uncommitted\n")
        (self.tmp / "results").mkdir()
        (self.tmp / "results" / "out.json").write_text('{"acc": 0.5}')
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"models": {"panel": self.PANEL}}))

    def run_panel(self, point, verdicts, prompt="Mode 1 -- review"):
        seen = []

        def fake(st, role, prompt, *a, panel_model="", cwd=None, **k):
            seen.append((panel_model, Path(cwd), prompt))
            self.assertNotEqual(Path(cwd), self.tmp)
            # each member sees the uncommitted tree and the ignored files
            self.assertIn("uncommitted", (Path(cwd) / "Plan.md").read_text())
            self.assertTrue((Path(cwd) / "results" / "out.json").exists())
            v = verdicts.get(panel_model)
            if v is not None:
                (Path(cwd) / "verdict.json").write_text(json.dumps(v))
                (Path(cwd) / "Evaluation.md").write_text(
                    f"review by {panel_model}\n")
            st["spent_usd"] = st.get("spent_usd", 0.0) + 0.5
            st.setdefault("roles", {})["evaluator_panel"] = {
                "sessions": 1, "minutes": 1.0, "usd": 0.5}
            return ""
        loop.claude = fake
        st = {"spent_usd": 1.0}
        loop.evaluator_verdict(st, prompt, point=point)
        return st, seen

    def test_the_panel_runs_blind_in_snapshots_and_leaves_one_verdict(self):
        (self.tmp / "baseline.json").write_text('{"lr": 0.5, "name": "b"}')
        loop.sh("git add baseline.json")
        q = {"claim": "the plan contradicts baseline", "quote": {
            "file": "baseline.json", "text": '{"lr": 0.5, "name"'}}
        st, seen = self.run_panel("contract", {
            self.PANEL[0]: {"verdict": "OK"},
            self.PANEL[1]: {"verdict": "REVISE", "blockers": [q]},
            self.PANEL[2]: {"verdict": "OK"}})
        self.assertEqual(sorted(m for m, _c, _p in seen), sorted(self.PANEL))
        self.assertEqual(len({c for _m, c, _p in seen}), 3)
        self.assertIn("one of 3 reviewers", seen[0][2])
        v = json.loads(loop.VERDICT.read_text())
        self.assertEqual(v["verdict"], "REVISE")
        ev = (self.tmp / "Evaluation.md").read_text()
        for m in self.PANEL:
            self.assertIn(f"review by {m}", ev)
        self.assertAlmostEqual(st["spent_usd"], 2.5)
        self.assertEqual(st["roles"]["evaluator_panel"]["sessions"], 3)
        self.assertEqual(len(loop.sh("git worktree list").stdout
                             .strip().splitlines()), 1)
        self.assertFalse(any(c.exists() for _m, c, _p in seen))
        log = (self.tmp / loop.PANEL_LOG).read_text().splitlines()
        self.assertTrue(json.loads(log[-1])["split"])

    def test_a_minority_gate_concern_is_advice(self):
        def ev(m):
            return ("- CRITERIA CONCERN: the bar is weak\n"
                    if m == self.PANEL[0] else "fine\n")
        def fake(st, role, prompt, *a, panel_model="", cwd=None, **k):
            (Path(cwd) / "verdict.json").write_text('{"verdict": "OK"}')
            (Path(cwd) / "Evaluation.md").write_text(ev(panel_model))
            return ""
        loop.claude = fake
        loop.evaluator_verdict({"spent_usd": 0.0}, "Mode 1", point="contract")
        self.assertEqual(loop.gate_concerns(), [])
        self.assertIn("advisory, minority",
                      (self.tmp / "Evaluation.md").read_text())

    def test_no_panel_point_or_no_panel_is_the_single_evaluator(self):
        calls = []

        def fake(st, role, prompt, *a, **k):
            calls.append(k.get("panel_model", ""))
            loop.VERDICT.write_text('{"verdict": "PASS"}')
            return ""
        loop.claude = fake
        loop.evaluator_verdict({}, "Mode 2", tier="audit")     # not a point
        self.assertEqual(calls, [""])
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"models": {"panel": ["claude-opus-5-5"]}}))
        loop.evaluator_verdict({}, "Mode 1", point="contract")  # one member
        self.assertEqual(calls, ["", ""])

    def test_a_dead_drivers_snapshots_are_removed_a_live_ones_kept(self):
        loop.sh("git add -A && git commit -qm two")
        dead = Path(tempfile.mkdtemp(prefix="cdd-panel-999999-0-")) / "tree"
        live = Path(tempfile.mkdtemp(
            prefix=f"cdd-panel-{os.getpid()}-1-")) / "tree"
        for p in (dead, live):
            loop.sh(f"git worktree add -q --detach {p} HEAD")
        loop.drop_stale_snapshots()
        listed = loop.sh("git worktree list").stdout
        self.assertNotIn(str(dead), listed)
        self.assertIn(str(live), listed)
        loop.drop_snapshot(live)

    def test_a_panel_is_validated(self):
        self.assertIn("two or more", loop.panel_problem({"panel": ["x"]}))
        self.assertIn("alias", loop.panel_problem(
            {"panel": ["claude-opus-5-5", "cursor:auto"]}))
        self.assertEqual(loop.panel_problem(
            {"panel": ["claude-opus-5-5", "cursor:grok-4.7-high"]}), "")


class TestPreview3AgyEffort(unittest.TestCase):
    """An agy model ID that names its effort gets no --effort flag."""

    def test_the_id_wins(self):
        cmd, _ = loop.other_cli("agy", "gemini-4-hydrogen-high", "medium",
                                "evaluator", "p")
        self.assertNotIn("--effort", cmd)
        cmd, _ = loop.other_cli("agy", "gemini-pro-orchestrator", "medium",
                                "evaluator", "p")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")

if __name__ == "__main__":
    unittest.main(verbosity=2 if "-v" in sys.argv else 1,
                  argv=[a for a in sys.argv if a != "-v"])
