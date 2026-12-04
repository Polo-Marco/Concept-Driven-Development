"""The ticket loop: verdicts, retries, adjudication, gates, carry, audits."""
import contextlib
import io
import json
import os
import shutil
import sys
import types
import unittest
from pathlib import Path

from harness import (
    DriverCase, FakeClock, LiveRunCase, OUTPUT_PLAN, PLAN, VALID_GOAL, loop)


TDD_PLAN = """# Plan

### Phase 1, Step 1: Writer with tests
**Output:** src/writer.py
**Test Contract:**
- test_writes: input -> writes results/out.json
**Boundary:** src/, results/out.json
**Run Command:** python3 src/writer.py 2>&1 | tee logs/latest.log
"""


CARRY_PLAN = """# Plan

### Phase 1, Step 1: First ticket
**Boundary:** src/

### Phase 1, Step 2: Second ticket
**Boundary:** src/other/

### Phase 1, Step 3: Third ticket
**Boundary:** src/third/
"""


TRIAL_PLAN = """# Plan

### Phase 1, Step 1: Only ticket
**Boundary:** src/
**Trial:** exit 1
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


class TestPauseAfter(DriverCase):
    """STAGES s6, s9, s18: three loops needed "stop after ticket N"; the
    workaround once deleted the checkpoints the user wanted."""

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

    VALID = VALID_GOAL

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

