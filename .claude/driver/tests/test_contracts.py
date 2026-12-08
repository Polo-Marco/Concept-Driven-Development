"""Goal.md and Experiment.md contracts, criteria, preflight, and the contract review."""
import json
import shutil
import tempfile
from pathlib import Path

from harness import DriverCase, HERE, PLAN, VALID_GOAL, loop, md_contract


class TestCheckCriteria(DriverCase):
    """check_criteria(): every criterion read off disk, fail-closed."""

    def check(self, payload, **crit):
        c = {"metric": "acc", "op": ">", "value": 0.0,
             "source": "results/out.json", **crit}
        cfg = self.write_goal(criteria=[c])
        if payload is None:
            (self.tmp / c["source"]).unlink(missing_ok=True)
        else:
            self.results(payload, c["source"])
        return loop.check_criteria(cfg)

    def test_a_met_threshold_passes_nested_or_flat(self):
        ok, res = self.check({"metrics": {"acc": 0.31}})
        self.assertTrue(ok)
        self.assertEqual(res[0]["actual"], 0.31)
        self.assertTrue(self.check({"acc": 0.31})[0])
        # absent from metrics{}, the flat key is read
        self.assertTrue(self.check({"metrics": {"other": 1}, "acc": 0.95},
                                   value=0.5)[0])

    def test_anything_else_fails_closed(self):
        for payload, crit, why in (
                ({"metrics": {"acc": 0.0}}, {}, "threshold not met"),
                (None, {}, "does not exist"),
                ("{not json", {}, "not readable JSON"),
                ({"metrics": {"other": 1}}, {}, "not in"),
                ({"metrics": {"acc": "high"}}, {}, "cannot compare"),
                ({"metrics": {"acc": True}}, {"value": 0.5}, "boolean"),
                ({"metrics": {"acc": False}}, {"op": ">=", "value": 0},
                 "boolean"),
                ('{"metrics": {"acc": NaN}}', {"op": "!=", "value": 1},
                 "finite"),
                ('{"metrics": {"acc": Infinity}}',
                 {"op": ">=", "value": 1e308}, "finite"),
                ('{"metrics": {"acc": -Infinity}}', {"op": "<=", "value": 0},
                 "finite"),
                # a writer's `null` reads red, not the stale flat key
                ({"metrics": {"acc": None}, "acc": 0.95}, {"value": 0.5},
                 "not in")):
            with self.subTest(payload=payload, crit=crit):
                ok, res = self.check(payload, **crit)
                self.assertFalse(ok)
                self.assertIn(why, res[0]["why"])

    def test_no_criteria_is_not_a_pass(self):
        ok, res = loop.check_criteria(self.write_goal(criteria=[]))
        self.assertFalse(ok)
        self.assertEqual(res, [])

    def test_all_operators(self):
        for op, val, actual, expect in [(">=", 1, 1, True),
                                        (">", 1, 1, False),
                                        ("<=", 1, 1, True),
                                        ("<", 1, 0, True),
                                        ("==", 1, 1, True),
                                        ("!=", 1, 1, False)]:
            ok, _ = self.check({"metrics": {"m": actual}}, metric="m", op=op,
                               value=val, source="r.json")
            self.assertEqual(ok, expect, f"{actual} {op} {val}")

    def test_source_outside_the_project_is_rejected(self):
        outside = Path(tempfile.mkdtemp(prefix="cdd-out-")).resolve()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "x.json").write_text('{"acc": 0.9}')
        for src in (str(outside / "x.json"),
                    "../" + outside.name + "/x.json"):
            ok, res = self.check(None, source=src, value=0.5)
            self.assertFalse(ok, f"{src} was read as evidence")
            self.assertIn("inside the project", res[0]["why"])

    def test_the_same_metric_in_two_files_is_two_criteria(self):
        self.results({"metrics": {"acc": 0.5}}, "results/a.json")
        self.results({"metrics": {"acc": 0.5}}, "results/b.json")
        _, crit = loop.check_criteria(self.write_goal(criteria=[
            {"metric": "acc", "op": ">", "value": 0.0, "source": s}
            for s in ("results/a.json", "results/b.json")]))
        self.assertEqual({loop.crit_key(r) for r in crit},
                         {"acc@results/a.json", "acc@results/b.json"})
        # a pre-8.1.12 state's bare names are dropped, never a regression
        self.assertEqual(loop.green_set({"criteria_green": ["acc"]}), set())
        self.assertEqual(
            loop.green_set({"criteria_green": ["acc", "acc@results/a.json"]}),
            {"acc@results/a.json"})


class TestValidateGoal(DriverCase):
    """validate_goal(): what a contract must carry before anything runs."""

    def without(self, key):
        return {k: v for k, v in VALID_GOAL.items() if k != key}

    def test_refused(self):
        V, c = VALID_GOAL, VALID_GOAL["criteria"][0]
        cursor = dict(loop.DEFAULT_MODELS, evaluator="cursor:grok-4.7-high")
        for cfg, needle in (
                (dict(V, criteria=[]), "criteria: must be a non-empty"),
                (self.without("criteria"), "criteria: must be a non-empty"),
                (dict(V, criteria=[dict(c, op="~=")]), "op '~='"),
                (dict(V, criteria=[dict(c, source="/tmp/x.json")]),
                 "inside the project"),
                (self.without("budgets"), "budgets: missing"),
                (dict(V, budgets={"max_iterations": 5}), "max_usd: missing"),
                (dict(V, budgets={"max_usd": "12"}),
                 "max_usd: '12' is not a number"),
                (dict(V, budgets={"max_usd": 12, "max_replans": True}),
                 "max_replans: True is not a number"),
                (dict(V, models=cursor, budgets={"max_usd": 10}),
                 "max_iterations: required"),
                (dict(V, preflight=[{"run": "true"}]),
                 "needs 'name' and 'run'"),
                (dict(V, preflight=[{"name": "x", "run": "true",
                                     "when": "sometimes"}]), "when must be"),
                (self.without("models"), "models: missing"),
                *[(dict(V, models=dict(V["models"], generator=alias)),
                   "models.generator")
                  for alias in ("opus", "sonnet", "haiku", "claude-opus",
                                "default")],
                (dict(V, models={r: m for r, m in V["models"].items()
                                 if r != "strategist"}), "models.strategist"),
                (dict(V, type="experimnt"), "type: 'experimnt'"),
                (self.without("type"), "type: None")):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.dies(loop.validate_goal, cfg))

    def test_accepted(self):
        cursor = dict(loop.DEFAULT_MODELS, evaluator="cursor:grok-4.7-high")
        unmetered = dict(VALID_GOAL, models=cursor,
                         budgets={"max_usd": 10, "max_iterations": 9})
        for cfg in (VALID_GOAL, unmetered,
                    dict(VALID_GOAL, preflight=[
                        {"name": "n", "run": "false",
                         "when": "first-start"}])):
            loop.validate_goal(cfg)
        self.assertEqual(loop.backends_in_use(unmetered),
                         ["claude", "cursor"])

    def test_model_ids(self):
        """A full ID, as Anthropic, Bedrock or Vertex spell it, or
        `<cli>:<model>`."""
        for m in ("claude-opus-5-5", "claude-haiku-4-5-20251001",
                  "us.anthropic.claude-opus-4-5-20251101-v1:0",
                  "anthropic.claude-sonnet-4-5-20250929-v1:0",
                  "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
                  "claude-opus-4-5@20251101",
                  "cursor:grok-4.7-high", "agy:gemini-4-hydrogen-high",
                  "cursor:claude-opus-5-5-high"):
            self.assertEqual(loop.model_problem(m), "", m)
        for m in ("opus", "claude-opus", "default", "sonnet-5", "",
                  "cursor:auto", "agy:", "cursor:grok 4.7", None,
                  "gpt:gpt-5"):
            self.assertNotEqual(loop.model_problem(m), "", m)
        self.assertEqual(
            loop.split_model("us.anthropic.claude-opus-4-5-v1:0"),
            ("claude", "us.anthropic.claude-opus-4-5-v1:0"))
        self.assertEqual(loop.split_model("cursor:grok-4.7-high"),
                         ("cursor", "grok-4.7-high"))


class TestProbe(DriverCase):
    """A bar the loop stops on names where its number came from."""

    def goal(self, **crit):
        base = {"metric": "parse_fail_rate", "op": "<=", "value": 0.05,
                "source": "results/x/judge.json"}
        base.update(crit)
        return dict(VALID_GOAL, criteria=[base])

    def test_a_stopping_bar_without_a_probe_refuses_to_start(self):
        msg = self.dies(loop.validate_goal, self.goal())
        self.assertIn("probe", msg)
        self.assertIn("parse_fail_rate", msg)
        self.assertIn('"reports"', msg, "the message must offer to report it")
        for crit in ({"probe": "  "}, {"probe": None}, {"probe": ["ran it"]},
                     # only the exact recorder form is exempt
                     {"op": ">", "value": 0}, {"op": ">=", "value": 0.5},
                     {"op": "<=", "value": 0}):
            self.dies(loop.validate_goal, self.goal(**crit))

    def test_accepted(self):
        for crit in (
                {"probe": "python -m judge smoke --n 40 -> 1/40 = 0.025"},
                {"metric": "n_missing", "op": "==", "value": 0,
                 "probe": "by construction: the template lists them"},
                {"op": ">=", "value": 0}, {"op": ">=", "value": 0.0}):
            loop.validate_goal(self.goal(**crit))

    def test_the_toy_goals_meet_the_contract_they_test(self):
        for name in ("toy_project.sh", "toy_experiment.sh"):
            src = (HERE / name).read_text()
            body = src.split("cat > Goal.md <<'GOALEOF'\n", 1)[1]
            loop.GOAL_MD.write_text(body.split("\nGOALEOF\n", 1)[0])
            self.assertEqual(loop.contract_error(loop.GOAL_MD), "", name)
            self.assertEqual(loop.goal_problems(
                loop.read_contract(loop.GOAL_MD)), [], name)


class TestPreflight(DriverCase):
    """preflight(): exit-code gated, quiet, and first-start checks skip
    on a resume."""

    CHECKS = [{"name": "env ok", "run": "true"},
              {"name": "results absent", "run": "false",
               "when": "first-start"}]

    def test_all_pass_and_their_output_is_not_logged(self):
        loop.preflight({"preflight": [
            {"name": "yes", "run": "true"},
            {"name": "leaky", "run": "echo sk-SECRET-abc123"}]})
        self.assertEqual([e for e in self.events()
                          if e["event"] == "preflight"][0]["detail"][:2],
                         "ok")
        self.assertNotIn("SECRET", loop.EVENTS.read_text())

    def test_any_failure_aborts(self):
        self.dies(loop.preflight, {"preflight": [
            {"name": "ok one", "run": "true"},
            {"name": "missing env", "run": "test -f .env"}]})
        # an `always` check fails a resume too
        self.dies(loop.preflight, {"preflight": [
            {"name": "endpoint", "run": "false"}]}, resume=True)

    def test_none_declared_is_logged_not_silent(self):
        loop.preflight({})
        self.assertTrue(any(e["event"] == "preflight_none"
                            for e in self.events()))

    def test_first_start_checks_run_once(self):
        cfg = self.write_goal(preflight=self.CHECKS)
        self.dies(loop.preflight, cfg, resume=False)
        loop.preflight(cfg, resume=True)             # does not die
        ev = [e for e in self.events() if e["event"] == "preflight_skipped"]
        self.assertEqual(len(ev), 1)
        self.assertIn("results absent", ev[0]["detail"])
        ran = [e["detail"] for e in self.events()
               if e["event"] == "preflight"]
        self.assertEqual(ran[-1], "ok   env ok")


class TestContractReview(DriverCase):
    """phase_contract_review(): fail-closed, every revision reviewed,
    bounded by rounds and money, remembered across a restart."""

    def reviewer(self, calls, verdicts=("OK",), usd=0.0, rewrite=False):
        """A stub session: the Evaluator writes the next verdict (the last
        repeats; None writes nothing), each call spends `usd`."""
        seq = list(verdicts)

        def fake(st, role, prompt, *a, **k):
            calls.append(role)
            st["spent_usd"] = st.get("spent_usd", 0.0) + usd
            if role == "evaluator":
                v = seq.pop(0) if len(seq) > 1 else seq[0]
                if v is not None:
                    loop.VERDICT.write_text(json.dumps(self.verdict(v)))
            if role == "planner" and rewrite:
                (self.tmp / "Plan.md").write_text(PLAN + "\n<!-- v2 -->\n")
            return ""
        return fake

    # preview.11: a review blocks through a blocker that names a check
    # and its consequence; `open` keeps a round-1 blocker by its id.
    B = {"check": "K2", "claim": "Step 2 reads a file no step writes",
         "consequence": "the Generator stops at Step 2"}
    VERDICTS = {
        "REVISE": {"verdict": "REVISE", "blockers": [B]},
        "OPEN": {"verdict": "REVISE", "open": ["B1"]},
        "SPEND": {"verdict": "REVISE", "blockers": [
            {"check": "K3", "claim": "Step 3 reads the held-out split",
             "consequence": "the split can never be read again"}]},
        "TASTE": {"verdict": "REVISE", "reason": "I would name it better",
                  "blockers": [{"claim": "the ticket titles are vague"}],
                  "carry": ["check the cache dir exists before Step 2"]},
    }

    def verdict(self, v):
        return v if isinstance(v, dict) else \
            self.VERDICTS.get(v, {"verdict": v})

    def test_missing_or_corrupt_verdict_is_revise_not_ok(self):
        calls = []
        loop.claude = self.reviewer(calls, (None,))
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})
        # each live session that wrote no verdict is asked once more
        self.assertEqual(calls.count("evaluator"),
                         2 * (loop.MAX_REVISIONS + 1))
        self.assertTrue(any(e["event"] == "contract_review_unreadable"
                            for e in self.events()))

        def corrupt(_st, role, prompt, *a, **k):
            loop.VERDICT.write_text("{broken")
            return ""
        loop.claude = corrupt
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})

    def test_the_last_revision_is_reviewed_not_discarded(self):
        calls, st = [], {}
        loop.claude = self.reviewer(calls, ("REVISE", "OK"))
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(st["phase"], "gate")
        self.assertEqual(calls, ["evaluator", "planner", "evaluator"])
        self.assertIn("OK after 1 revision", st["contract"])

    def test_no_revision_is_bought_that_nothing_will_review(self):
        calls, st = [], {}
        loop.claude = self.reviewer(calls, ("REVISE", "OPEN"))
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls[-1], "evaluator")
        self.assertEqual(calls.count("planner"), loop.MAX_REVISIONS)
        self.assertEqual(calls.count("evaluator"), loop.MAX_REVISIONS + 1)

    # ---- preview.11: the review converges ------------------------------

    def prompts(self, verdicts):
        """Run a review; returns (state, [(role, prompt)])."""
        seen, st, seq = [], {}, list(verdicts)

        def fake(_st, role, prompt, *a, **k):
            seen.append((role, prompt))
            if role == "evaluator":
                v = seq.pop(0) if len(seq) > 1 else seq[0]
                loop.VERDICT.write_text(json.dumps(self.verdict(v)))
            return ""
        loop.claude = fake
        try:
            loop.phase_contract_review(self.write_goal(), st)
        except SystemExit:
            st["exited"] = True
        return st, seen

    def test_a_blocker_names_a_check_and_its_consequence(self):
        st, seen = self.prompts(("TASTE",))
        self.assertEqual([r for r, _ in seen], ["evaluator"])
        self.assertEqual(st["phase"], "gate")
        self.assertIn("OK after 0 revision", st["contract"])
        carried = " | ".join(i["line"] for i in st["carry"])
        self.assertIn("the ticket titles are vague (advice", carried)
        self.assertIn("check the cache dir exists", carried)
        self.assertIn("named no blocker: I would name it better", carried)
        for k in loop.CONTRACT_CHECKS:
            self.assertIn(f"  {k}: ", seen[0][1])

    def test_round_two_reads_the_change_and_the_open_blockers_only(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        st, seen = self.prompts(("REVISE", "OK"))
        roles = [r for r, _ in seen]
        self.assertEqual(roles, ["evaluator", "planner", "evaluator"])
        self.assertIn("[B1 K2] Step 2 reads a file no step writes",
                      seen[1][1])
        self.assertIn("round 2: the change only", seen[2][1])
        self.assertIn("[B1 K2] Step 2 reads a file no step writes",
                      seen[2][1])
        self.assertIn("allowed only where the text changed", seen[2][1])
        self.assertEqual((self.tmp / loop.CONTRACT_KEPT / "Plan.md")
                         .read_text(), PLAN)
        self.assertEqual(st["review"]["blockers"], [])

    def test_an_open_blocker_rides_as_carry_and_the_experiment_runs(self):
        st, seen = self.prompts(("REVISE", "OPEN"))
        self.assertNotIn("exited", st)
        self.assertEqual(st["phase"], "gate")
        self.assertIn("cleared with 1 open blocker(s) carried (B1 K2)",
                      st["contract"])
        self.assertIn("open review blocker K2: Step 2 reads a file",
                      " | ".join(i["line"] for i in st["carry"]))
        self.assertIn("contract_open", [e["event"] for e in self.events()])
        self.assertNotIn("escalate", [e["event"] for e in self.events()])

    def test_what_a_replan_cannot_put_back_still_ends_it(self):
        st, _ = self.prompts(("SPEND", {"verdict": "REVISE",
                                        "open": ["B1"]}))
        self.assertTrue(st.get("exited"))
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("what a replan cannot put back", esc[0]["detail"])
        self.assertIn("[B1 K3] Step 3 reads the held-out split",
                      esc[0]["detail"])

    def test_a_new_blocker_in_round_two_is_numbered_on(self):
        st, _ = self.prompts(("REVISE", {
            "verdict": "REVISE", "open": [], "blockers": [
                {"check": "k1", "claim": "the fix lets a fixture write the "
                                         "source", "consequence": "green "
                                                                  "with no run"}]}))
        self.assertEqual([(b["id"], b["check"])
                          for b in st["review"]["blockers"]], [("B2", "K1")])
        self.assertIn("(B2 K1)", st["contract"])

    def test_a_gate_refusal_costs_no_round(self):
        bad = PLAN.replace("**Boundary:** src/other/",
                           "**Boundary:** `src/other/` (new files)")
        (self.tmp / "Plan.md").write_text(bad)
        self.assertTrue(loop.plan_problems(self.write_goal(), bad))
        seen, st, fixed = [], {}, []

        def fake(_st, role, prompt, *a, **k):
            seen.append(role)
            if role == "planner" and "deterministic gate" in prompt:
                fixed.append(1)
                if len(fixed) == 2:
                    (self.tmp / "Plan.md").write_text(PLAN)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(self.verdict(
                    "REVISE" if seen.count("evaluator") == 1 else "OK")))
            return ""
        loop.claude = fake
        loop.phase_contract_review(self.write_goal(), st)
        # two free fixes, then a full review AND its revision's review
        self.assertEqual(seen, ["planner", "planner", "evaluator",
                                "planner", "evaluator"])
        self.assertEqual(st["phase"], "gate")
        self.assertEqual(st["review_rounds"], 1)

    def test_a_plan_the_gate_keeps_refusing_ends(self):
        bad = PLAN.replace("**Boundary:** src/other/",
                           "**Boundary:** `src/other/` (new files)")
        (self.tmp / "Plan.md").write_text(bad)
        seen = []
        loop.claude = lambda _st, role, *a, **k: seen.append(role) or ""
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})
        self.assertEqual(seen, ["planner"] * loop.MAX_GATE_FIXES)
        self.assertIn("deterministic plan gate after",
                      [e for e in self.events()
                       if e["event"] == "escalate"][0]["detail"])

    # ---- money: half of max_usd before the gate ------------------------

    def test_rounds_stop_once_the_pregate_share_is_gone(self):
        calls, st = [], {}
        loop.claude = self.reviewer(calls, ("REVISE",), usd=3.0)
        loop.phase_contract_review(self.write_goal(), st)   # cap $10
        self.assertEqual(st["phase"], "gate")
        self.assertEqual(calls, ["evaluator", "planner"])
        self.assertIn("contract_review_halted",
                      [e["event"] for e in self.events()])
        self.assertIn("NOT completed", st["contract"])

    def test_the_share_counts_this_plan_phase_only(self):
        # preview.8: a replan after $6 of $10 went on execution still
        # gets its revision reviewed (847 experiment toy)
        calls, st = [], {"spent_usd": 6.0, "plan_phase_usd": 6.0}
        loop.claude = self.reviewer(calls, ("REVISE", "OK"), usd=1.0)
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls, ["evaluator", "planner", "evaluator"])
        self.assertIn("OK", st["contract"])

    def test_the_first_review_is_always_bought(self):
        calls, st = [], {"spent_usd": 9.5}                 # over half
        loop.claude = self.reviewer(calls, ("OK",), usd=3.0)
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls.count("evaluator"), 1)
        self.assertEqual(st["phase"], "gate")
        self.assertIn("OK", st["contract"])

    def test_a_hard_breach_escalates_rather_than_gating(self):
        calls = []
        loop.claude = self.reviewer(calls, ("REVISE",), usd=3.0)
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(),
                                       {"spent_usd": 10.0})
        self.assertEqual(calls, [], "nothing is bought past the cap")
        self.assertTrue(any(e["event"] == "escalate" and
                            "contract review" in e.get("detail", "")
                            for e in self.events()))

    # ---- rounds: max_review_rounds across replans ----------------------

    def test_the_cap_counts_across_replans_and_lists_the_rounds(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: ""            # no verdict -> REVISE
        st = {"review_rounds": loop.MAX_REVIEW_ROUNDS, "replans": 1,
              "review_log": ["replan #0 revision 1: REVISE"]}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(type="build"), st)
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("max_review_rounds", esc[0]["detail"])
        self.assertIn("replan #0 revision 1: REVISE", esc[0]["detail"])
        self.assertIn("first review, uncounted", esc[0]["detail"])
        self.assertEqual(st["review_rounds"], loop.MAX_REVIEW_ROUNDS)

    def test_only_re_reviews_count(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: ""
        st = {}
        with self.assertRaises(SystemExit):     # MAX_REVISIONS exhausted
            loop.phase_contract_review(self.write_goal(type="build"), st)
        self.assertEqual(st["review_rounds"], loop.MAX_REVISIONS)
        self.assertEqual(len(st["review_log"]), loop.MAX_REVISIONS + 1)

    def test_a_first_review_at_the_cap_is_still_bought(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        st = {"review_rounds": loop.MAX_REVIEW_ROUNDS, "replans": 1}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(type="build"), st)
        self.assertEqual(set(calls), {"evaluator"})

    def test_the_cap_is_a_budget(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: ""
        cfg = self.write_goal(type="build",
                              budgets={"max_usd": 10, "max_iterations": 8,
                                       "max_review_rounds": 20})
        st = {"review_rounds": 7}
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(cfg, st)
        self.assertEqual(st["review_rounds"], 8)      # 1 re-review

    # ---- resume: a review already bought is not bought again -----------

    def resumed(self, memo, rewrite=False):
        (self.tmp / "Plan.md").write_text(PLAN)
        calls = []
        loop.claude = self.reviewer(calls, ("OK",), rewrite=rewrite)
        st = {"spent_usd": 0.0, "review": memo}
        loop.phase_contract_review(self.write_goal(), st)
        return calls, st

    def test_an_ok_review_of_an_unchanged_plan_is_not_rebought(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        calls, st = self.resumed({"plan_hash": loop.plan_hash(),
                                  "verdict": "OK", "revision": 0})
        self.assertEqual(calls, [])
        self.assertEqual(st["phase"], "gate")
        self.assertTrue(any(e["event"] == "contract_review_reused"
                            for e in self.events()))

    def test_a_revise_of_an_unchanged_plan_buys_the_revision_first(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        calls, st = self.resumed({"plan_hash": loop.plan_hash(),
                                  "verdict": "REVISE", "revision": 0,
                                  "blockers": [dict(self.B, id="B1")]},
                                 rewrite=True)
        self.assertEqual(calls, ["planner", "evaluator"])
        self.assertEqual(st["phase"], "gate")

    def test_a_changed_plan_is_reviewed_afresh_and_remembered(self):
        calls, st = self.resumed({"plan_hash": "stale", "verdict": "OK",
                                  "revision": 0})
        self.assertEqual(calls, ["evaluator"])
        self.assertEqual(st["review"]["plan_hash"], loop.plan_hash())
        self.assertEqual(st["review"]["verdict"], "OK")

    def test_the_round_count_resumes_too(self):
        # the last round was already bought and left a blocker open: it
        # is not bought again, and the blocker rides as carry
        (self.tmp / "Plan.md").write_text(PLAN)
        calls, st = self.resumed({
            "plan_hash": loop.plan_hash(), "verdict": "REVISE",
            "revision": loop.MAX_REVISIONS,
            "blockers": [dict(self.B, id="B1")]})
        self.assertEqual(calls, [])
        self.assertIn("cleared with 1 open blocker", st["contract"])


class TestCriteriaDue(DriverCase):
    """A criterion is evidence once its owning ticket ran; a later
    ticket's file read early neither greens nor regresses."""

    PLAN_LATER_OWNER = """# Plan

### Phase 1, Step 1: Runtime probe
**Boundary:** src/probe.py

### Phase 2, Step 2: Global regression test phase
**Boundary:** results/out.json
**Run Command:** pytest
"""

    def test_due_follows_the_owner(self):
        cfg, plan = self.write_goal(), self.PLAN_LATER_OWNER
        done = plan.replace("### Phase 2, Step 2:", "### Phase 2, Step 2 [x]:")
        for p, ticket, want in (
                (plan, "Phase 1, Step 1", [(False, "Phase 2, Step 2")]),
                (plan, "Phase 2, Step 2", [(True, "Phase 2, Step 2")]),
                (done, "Phase 3, Step 1", [(True, "Phase 2, Step 2")]),
                # unowned (the driver's trial writes it): always due
                ("# Plan\n\n### Phase 1, Step 1: T\n**Boundary:** logs/\n",
                 "Phase 1, Step 1", [(True, None)])):
            self.assertEqual(loop.criteria_due(cfg, p, ticket), want, ticket)

    def test_stale_evidence_neither_greens_nor_regresses(self):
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
                    (self.tmp / "logs" / "latest.log").write_text("ran")
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        ev = self.events()
        self.assertFalse([e for e in ev if e["event"] == "first_green"
                          and e.get("ticket") in (None, "Phase 1, Step 1")
                          and "acc" in e["detail"]
                          and st["iteration"] == 1])
        self.assertEqual([e for e in ev if e["event"] == "regression"], [])
        self.assertFalse([r for r in self.ledger()
                          if r["verdict"] == "RETRY"])
        self.assertTrue([e for e in ev if e["event"] == "criterion"
                         and e["detail"].startswith("pend")])

    def test_one_file_going_red_is_a_regression_of_that_file_only(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}}, "results/a.json")
        self.results({"metrics": {"acc": 0.5}}, "results/b.json")

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":                 # breaks ONE of them
                self.results({"metrics": {"acc": 0.0}}, "results/b.json")
            return "done"
        loop.claude = fake
        st = self.iterate_state(criteria_green=["acc@results/a.json",
                                                "acc@results/b.json"])
        loop.phase_iterate(self.write_goal(
            criteria=[{"metric": "acc", "op": ">", "value": 0.0, "source": s}
                      for s in ("results/a.json", "results/b.json")],
            evaluation_cadence="final-pass"), st)
        regressions = [e for e in self.events() if e["event"] == "regression"]
        self.assertIn("acc@results/b.json", regressions[0]["detail"])
        self.assertNotIn("acc@results/a.json", regressions[0]["detail"])


class TestEvidenceGate(DriverCase):
    """evidence_gate(): nothing may already exist at a path a criterion
    reads."""

    def test_a_fresh_loop_refuses_evidence_it_did_not_produce(self):
        cfg = self.write_goal(criteria=[
            {"metric": "passed", "op": ">=", "value": 1,
             "source": "results/out.json"},
            {"metric": "failed", "op": "==", "value": 0,
             "source": "results/out.json"}])
        self.results({"metrics": {"passed": 3, "failed": 0}})
        with self.assertRaises(SystemExit):
            loop.evidence_gate(cfg)
        detail = [e for e in self.events()
                  if e["event"] == "evidence_predates_loop"]
        self.assertEqual(detail[0]["detail"], "results/out.json")  # once

    def test_a_clean_tree_or_a_per_loop_path_passes_silently(self):
        loop.evidence_gate(self.write_goal())
        self.results({"metrics": {"acc": 0.9}},
                     "results/20260814-run/out.json")
        loop.evidence_gate(self.write_goal(criteria=[
            {"metric": "acc", "op": ">", "value": 0.0,
             "source": "results/20260818-run/out.json"}]))
        self.assertEqual(self.events(), [])


class TestCriteriaAmended(DriverCase):
    """Criteria re-read when a gate clears or at a resume, each change
    recorded as `criteria_amended`; budgets reload, criteria do not."""

    def amended(self):
        return [e for e in self.events() if e["event"] == "criteria_amended"]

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
        ev = self.amended()
        self.assertEqual(len(ev), 1)
        self.assertIn("~ acc@results/out.json: > 0.0 -> > 0.5",
                      ev[0]["detail"])
        self.assertIn("+ n@results/out.json >= 10", ev[0]["detail"])

    def test_an_unchanged_file_is_silent(self):
        loop.reload_criteria(self.write_goal())
        self.assertEqual(self.events(), [])

    def test_a_refused_amendment_leaves_the_old_bar(self):
        for crit, why in (({"metric": "acc", "op": "~", "value": 1}, ""),
                          ({"metric": "acc", "op": ">", "value": 0.9,
                            "source": "results/out.json"}, "probe")):
            cfg = self.write_goal()
            self.write_goal(criteria=[crit])
            loop.reload_criteria(cfg)
            self.assertEqual(cfg["criteria"][0]["value"], 0.0)
            refused = [e for e in self.events()
                       if e["event"] == "criteria_amendment_refused"]
            self.assertIn(why, refused[-1]["detail"])
        self.assertEqual(self.amended(), [])

    def test_converting_to_a_recorder_needs_no_probe(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": ">=", "value": 0,
                                   "source": "results/out.json"}])
        loop.reload_criteria(cfg)
        self.assertEqual(cfg["criteria"][0]["op"], ">=")

    def test_budgets_reload_still_leaves_criteria_frozen(self):
        cfg = self.write_goal()
        self.write_goal(criteria=[{"metric": "acc", "op": ">",
                                   "value": 0.9,
                                   "source": "results/out.json"}])
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.0)

    def test_an_edit_made_while_stopped_is_recorded_at_resume(self):
        cfg = self.write_goal()
        st = self.iterate_state(criteria=cfg["criteria"])
        loop.criteria_at_resume(cfg, st)
        self.assertEqual(self.amended(), [])               # unchanged
        cfg = self.write_goal(criteria=[dict(cfg["criteria"][0], value=0.5)])
        loop.criteria_at_resume(cfg, st)
        ev = self.amended()
        self.assertEqual(len(ev), 1)
        self.assertIn("while the driver was stopped", ev[0]["detail"])
        self.assertIn("-> > 0.5", ev[0]["detail"])
        self.assertEqual(st["criteria"], cfg["criteria"])

    def test_the_baseline_is_set_at_first_start_and_at_a_gate(self):
        cfg = self.write_goal()
        st = self.iterate_state()
        loop.criteria_at_resume(cfg, st)
        self.assertEqual(self.amended(), [])
        self.assertEqual(st["criteria"], cfg["criteria"])
        st = self.iterate_state(criteria=[])
        loop.flush_pregate = lambda what: ""
        loop.gate_cleared(cfg, st, "plan approved")
        self.assertEqual(st["criteria"], cfg["criteria"])


class TestGoalAndExperimentContracts(DriverCase):
    """Goal.md and Experiment.md: one contract block each, what each
    must name, and how the goal's caps reach an experiment."""

    def test_one_contract_block_strictly(self):
        p = self.tmp / "Goal.md"
        p.write_text("# Goal\n")
        self.assertIn("no `## Contract`", loop.contract_error(p))
        p.write_text("## Contract\n```json\n{oops\n```\n")
        self.assertIn("not valid JSON", loop.contract_error(p))
        p.write_text(md_contract("Goal", {"goal": "g"}))
        self.assertEqual(loop.read_contract(p), {"goal": "g"})

    def test_the_goal_contract_needs_budgets_and_every_role(self):
        bad = loop.goal_problems({"goal": "", "budgets": {"max_usd": 5},
                                  "models": {"planner": "opus"}})
        text = " ".join(bad)
        for k in ("goal:", "max_experiments", "models.strategist",
                  "models.planner"):
            self.assertIn(k, text)
        self.assertEqual(loop.goal_problems(
            {"goal": "g", "budgets": {"max_usd": 5, "max_experiments": 2},
             "models": dict(loop.DEFAULT_MODELS)}), [])

    def test_the_experiment_names_a_live_unknown_and_its_outcomes(self):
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

    def test_recorders_alone_cannot_read_red(self):
        """preview.8 (the 847 toys): all `>= 0` let an empty run pass."""
        f = {"known": [], "ruled_out": [], "open": [("U1", "q")],
             "history": []}
        text = "## From the direction to this experiment\n" + "x" * 60
        rec = {"metric": "n", "op": ">=", "value": 0, "source": "r.json"}
        bad = loop.experiment_problems(
            text, {"answers": "U1", "criteria": [rec, rec]}, f)
        self.assertIn("every criterion only reports a value", " ".join(bad))
        ran = dict(rec, op=">=", value=1,
                   probe="by construction: nothing ran writes 0")
        self.assertEqual(loop.experiment_problems(
            text, {"answers": "U1", "criteria": [rec, ran]}, f), [])

    def test_models_come_from_the_goal_and_budgets_are_clamped(self):
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    planner="claude-sonnet-5-5"),
                        budgets={"max_usd": 50, "max_iterations": 9})
        loop.save(loop.GSTATE, {"kind": "goal", "caps": {"max_usd": 12.5}})
        cfg = loop.experiment_cfg()
        self.assertEqual(cfg["budgets"]["max_usd"], 12.5)
        self.assertEqual(cfg["models"]["planner"], "claude-sonnet-5-5")

    def test_the_goals_max_iterations_caps_each_experiment(self):
        self.write_goal(budgets={"max_usd": 50, "max_iterations": 30})
        gs = {"kind": "goal", "spent_usd": 0.0, "gpu_hours": 0.0,
              "experiments": []}
        loop.begin_experiment({"budgets": {"max_usd": 10,
                                           "max_iterations": 7}}, gs)
        self.assertEqual(gs["caps"]["max_iterations"], 7)
        self.assertEqual(loop.experiment_cfg()["budgets"]["max_iterations"], 7)
