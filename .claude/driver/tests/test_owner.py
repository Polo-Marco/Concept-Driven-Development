"""preview.12: the reports criterion and the size caps; the owner's queue
(`next`) and `end-experiment`."""
import json

from harness import DriverCase, GoalWorld, loop, md_contract

PLAN9 = "# Plan\n\n" + "".join(
    f"### Phase 1, Step {n}: ticket {n}\n**Boundary:** src/t{n}.py\n\n"
    for n in range(1, 10))


class TestReports(DriverCase):

    def cfg(self, **over):
        self.write_goal(criteria=[
            {"metric": "n_runs", "op": ">=", "value": 1,
             "probe": "by construction: nothing ran writes 0",
             "source": "results/e1/summary.json"},
            {"reports": ["loss", "acc", "seconds"],
             "source": "results/e1/summary.json"}], **over)
        return loop.experiment_cfg()      # as the driver reads it

    def test_one_criterion_carries_every_reported_value(self):
        cfg = self.cfg()
        self.assertEqual(loop.contract_problems(cfg), [])
        ok, r = loop.check_criteria(cfg)
        self.assertFalse(ok)
        self.assertEqual(r[1]["why"], "source file does not exist")
        for none in (None, "", float("nan")):
            self.results({"metrics": {"n_runs": 3, "loss": 0.1,
                                      "acc": none}},
                         "results/e1/summary.json")
            ok, r = loop.check_criteria(cfg)
            self.assertFalse(ok)
            self.assertEqual(r[1]["actual"], 2)
            self.assertIn("the file holds no value for: acc, seconds",
                          r[1]["why"])
        self.assertIn("FAIL values_not_reported == 0", loop.criteria_line(r[1]))
        self.results({"metrics": {"n_runs": 3, "loss": 0.1, "acc": 0.0,
                                  "seconds": 12}}, "results/e1/summary.json")
        ok, r = loop.check_criteria(cfg)
        self.assertTrue(ok)
        self.assertEqual(len(r), 2)
        # nothing is compared with it, so it need not be a number
        self.results({"metrics": {"n_runs": 3, "loss": ["a", "b"],
                                  "acc": "refused", "seconds": False}},
                     "results/e1/summary.json")
        self.assertTrue(loop.check_criteria(cfg)[0])

    def test_a_malformed_reports_list_is_refused(self):
        for bad in ([], "loss", ["loss", "loss"], ["loss", 3]):
            self.write_goal(criteria=[
                {"metric": "n", "op": ">=", "value": 1, "probe": "by "
                 "construction: x", "source": "results/e/s.json"},
                {"reports": bad, "source": "results/e/s.json"}])
            cfg = loop.experiment_cfg()
            self.assertIn("`reports` is a non-empty list",
                          " ".join(loop.contract_problems(cfg)), bad)

    def test_reported_values_alone_cannot_read_red(self):
        cfg = {"answers": "new", "question": "q", "criteria": [
            loop.norm_criterion({"reports": ["a"], "source": "r.json"}),
            {"metric": "b", "op": ">=", "value": 0, "source": "r.json"}]}
        text = "## From the direction to this experiment\n" + "x" * 60
        self.assertIn("every criterion only reports a value",
                      " ".join(loop.experiment_problems(
                          text, cfg, loop.findings_read())))

    def test_an_experiment_holds_twelve_bars(self):
        bars = [{"metric": f"m{i}", "op": ">=", "value": 1,
                 "probe": "by construction: x", "source": "r.json"}
                for i in range(13)]
        text = "## From the direction to this experiment\n" + "x" * 60
        cfg = {"answers": "new", "question": "q", "criteria": bars + [
            loop.norm_criterion({"reports": ["a", "b"], "source": "r.json"})]}
        f = loop.findings_read()
        self.assertIn("13 criteria, and an experiment holds at most 12",
                      " ".join(loop.experiment_problems(text, cfg, f)))
        cfg["criteria"] = bars[:12] + cfg["criteria"][-1:]
        self.assertEqual(loop.experiment_problems(text, cfg, f), [])

    def test_a_plan_holds_eight_tickets_still_to_run(self):
        cfg = self.write_goal()
        self.assertIn("9 tickets are still to run, and a plan holds at "
                      "most 8", " ".join(loop.plan_problems(cfg, PLAN9)))
        done = PLAN9.replace("### Phase 1, Step 1: ticket 1",
                             "### [x] Phase 1, Step 1: ticket 1")
        done = loop.mark_done(PLAN9, "Phase 1, Step 1") or done
        self.assertNotIn("still to run", " ".join(
            loop.plan_problems(cfg, done)))

    def test_the_caps_are_the_users_to_set(self):
        cfg = self.write_goal()
        self.write_goal_md(budgets={"max_usd": 10, "max_experiments": 2,
                                    "max_tickets": 12})
        self.assertNotIn("still to run", " ".join(
            loop.plan_problems(cfg, PLAN9)))

    def write_goal_md(self, **over):
        g = {"goal": "g", "budgets": {"max_usd": 10, "max_experiments": 2},
             "models": dict(loop.DEFAULT_MODELS), **over}
        loop.GOAL_MD.write_text(md_contract("Goal", g))
        return g

    def test_a_goal_holds_fifteen_bars_and_is_checked_before_it_starts(self):
        bars = [{"metric": f"m{i}", "op": ">=", "value": 1,
                 "source": "results/final.json"} for i in range(16)]
        g = self.write_goal_md(reached=bars + [
            {"reports": ["a", "b"], "source": "results/final.json"}])
        g = loop.read_contract(loop.GOAL_MD)
        self.assertEqual(loop.goal_problems(g), [])
        self.assertIn("`reached` has 16 bars, and a goal holds at most 15",
                      " ".join(loop.goal_size_problems(g)))
        self.assertIn("16 bars", self.dies(self.run_cmd, "review-goal"))
        g["reached"] = g["reached"][1:]
        self.assertEqual(loop.goal_size_problems(g), [])


class TestOwnersQueue(GoalWorld):

    def test_next_lists_adds_and_clears(self):
        self.assertIn("nothing queued", self.run_cmd("next"))
        out = self.run_cmd("next", "three", "judges", "without", "Muse")
        self.assertIn("1. three judges without Muse", out)
        self.run_cmd("next", "then the legal run")
        self.assertEqual([r["text"] for r in loop.queue_read()],
                         ["three judges without Muse", "then the legal run"])
        self.assertIn("cleared 2", self.run_cmd("next", "--clear"))
        self.assertEqual(loop.queue_read(), [])
        self.assertIn("/next.jsonl", loop.DRIVER_IGNORED)

    def test_the_strategist_writes_the_owners_step_and_chooses_nothing(self):
        self.run_cmd("next", "measure acc with the new harness")
        fired, real = [], loop.event
        self.addCleanup(setattr, loop, "event", real)
        loop.event = lambda kind, **kw: (fired.append(kind),
                                         real(kind, **kw))[1]
        gs = self.run_goal()
        first = next(p for r, p in self.prompts if r == "strategist")
        self.assertIn("THE OWNER HAS SET THE NEXT STEP", first)
        self.assertIn("measure acc with the new harness", first)
        self.assertEqual(gs["experiments"][0]["from_owner"],
                         "measure acc with the new harness")
        self.assertNotIn("from_owner", gs["experiments"][1])
        later = [p for r, p in self.prompts if r == "strategist"][1]
        self.assertNotIn("THE OWNER HAS SET", later)
        self.assertEqual(loop.queue_read(), [])
        self.assertEqual(fired.count("owner_step"), 1)

    def test_a_declaration_waits_for_the_owners_step(self):
        self.run_cmd("next", "one more measurement first")
        tries = []

        def declare(st, prompt):
            tries.append(prompt)
            if len(tries) == 1:
                loop.STRATEGY.write_text(json.dumps(
                    {"decision": "reached", "evidence": "results/best.json"}))
                return "done"
            return None                      # then the default: Experiment.md
        self.script["strategist"] = [declare, declare]
        g = loop.read_contract(loop.GOAL_MD)
        gs = loop.load_gstate(g)
        self.assertEqual(loop.phase_strategize(g, gs), "experiment")
        self.assertIn("a declaration waits until it has run", tries[1])

    def test_a_finished_goal_takes_no_next_step(self):
        loop.GSTATE.write_text(json.dumps(
            {"kind": "goal", "phase": "awaiting_signoff"}))
        self.assertIn("waits for your sign-off",
                      self.dies(self.run_cmd, "next", "more"))


class TestEndExperiment(DriverCase):

    def test_the_command_needs_an_experiment_and_a_reason(self):
        self.assertIn("usage", self.dies(self.run_cmd, "end-experiment"))
        self.assertIn("no experiment is in flight",
                      self.dies(self.run_cmd, "end-experiment", "why"))

    def test_the_owner_ends_it_at_the_next_safe_point(self):
        loop.STATE.write_text(json.dumps({"phase": "iterate"}))
        out = self.run_cmd("end-experiment", "the roster changed")
        self.assertIn("ends at the next safe point", out)
        self.assertEqual(loop.end_flag().read_text().strip(),
                         "the roster changed")
        with self.assertRaises(SystemExit):
            loop.end_check()
        esc = [e for e in self.events() if e["event"] == "escalate"][-1]
        self.assertEqual(esc["detail"],
                         "ended by the owner: the roster changed")
        outcome, why = loop.classify({"phase": "iterate"}, 0)
        self.assertEqual(outcome, "ended")
        self.assertIn("ended by the owner", why)
        loop.remove_ephemeral()
        self.assertFalse(loop.end_flag().exists())

    def test_without_the_flag_nothing_ends(self):
        loop.end_check()

    def test_every_phase_checks_it(self):
        loop.APPROVALS.mkdir(exist_ok=True)
        loop.end_flag().write_text("stop\n")
        (self.tmp / "Plan.md").write_text("# Plan\n")
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: self.fail("a session was bought")
        for phase in (loop.phase_plan, loop.phase_contract_review,
                      loop.phase_iterate, loop.phase_final):
            with self.assertRaises(SystemExit):
                phase(cfg, {"phase": "x", "iteration": 0})
