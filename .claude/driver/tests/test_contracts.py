"""Goal.md and Experiment.md contracts, criteria, preflight, and the contract review."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from harness import (
    DriverCase, HERE, HookCaller, PLAN, VALID_GOAL, loop, md_contract)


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

    VALID = VALID_GOAL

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
        self.assertEqual(HookCaller().call("planner", "Write",
                                            {"file_path": "/repo/Concept.md"}),
                         HookCaller.DENY)

