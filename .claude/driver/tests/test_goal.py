"""The goal: the experiment chain, endings, Findings, the goal review, the panel."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from harness import (
    DriverCase, FINDINGS_START, GoalWorld, HERE, loop, md_contract, member)


class TestSignoffLeftovers(DriverCase):
    """A new goal does not start over a signed-off one left unmerged, or
    from the Goal.md that was already signed off (twaiOcrV2 retro,
    problem 9)."""

    def test_the_next_goal_waits_for_the_merge_and_a_new_goal(self):
        sh = loop.sh
        sh("git init -q -b master . && git config user.name t && "
           "git config user.email t@t && git commit -q --allow-empty -m b")
        sh("git checkout -q -b loop/raise-acc && git commit -q --allow-empty"
           " -m 'goal(loop): signed off (caveats) -- raise acc' && "
           "git checkout -q master")
        why = loop.signoff_leftovers({"goal": "next"})
        self.assertIn("loop/raise-acc is not merged", why)
        sh("git merge -q --ff-only loop/raise-acc")
        self.assertIn("already signed off ('raise acc')",
                      loop.signoff_leftovers({"goal": "raise acc"}))
        self.assertEqual(loop.signoff_leftovers({"goal": "next"}), "")
        old = self.tmp / "journal" / "raw" / "goal-1"
        old.mkdir(parents=True)
        (old / "Goal.md").write_text(md_contract("Goal", {"goal": "older"}))
        self.assertIn("already signed off",
                      loop.signoff_leftovers({"goal": "older"}))
        sh("git checkout -q -b loop/other && git commit -q --allow-empty "
           "-m 'wip(loop): not signed off' && git checkout -q master")
        self.assertEqual(loop.signoff_leftovers({"goal": "next"}), "")
        sh("git checkout -q -b loop/x && git commit -q --allow-empty -m "
           "'goal(loop): signed off (accept) -- x' && git checkout -q master")
        self.write_goal()
        self.assertIn("loop/x is not merged", self.run_cmd("check"))
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_cmd("start", "--no-push")
        self.assertIn("loop/x is not merged", err.getvalue())


class TestPreview7Goal(GoalWorld):
    """twaiOcrV2 retro and Mark's choices of 2026-12-07: the human at the
    front, at the end, and when the direction needs them (redirect);
    the human step done by an Evaluator before 'reached'; decisions only
    the user can make, numbered."""

    def declare_redirect(self, st, prompt, question="Is a scan judged by "
                         "the text layer or by the image?"):
        loop.STRATEGY.write_text(json.dumps(
            {"decision": "redirect", "evidence": "e1: the text layer is "
             "empty on 18 % of pages", "question": question}))
        return "done"

    def test_a_confirmed_redirect_waits_for_a_changed_reviewed_goal(self):
        self.goal.pop("reached")
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.script["strategist"] = [
            lambda st, p: self.declare_redirect(st, p, question=""),
            self.declare_redirect]
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "redirected")
        self.assertIn("strategist_refused", self.kinds())    # no question
        self.assertIn("goal_redirect", self.kinds())
        self.assertIn("text layer or by the image", gs["redirect"]["question"])
        self.assertIn("waiting for you", loop.redirect_problem(gs))
        out = self.run_cmd("status")
        self.assertIn("WAITING FOR YOU: the direction needs you", out)
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_cmd("start", "--here", "--no-push")
        self.assertIn("waiting for you", err.getvalue())
        gs = self.run_goal()                                   # unchanged
        self.assertEqual(gs["phase"], "redirected")
        self.goal["goal"] = "raise acc on scans, judged by the image"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.assertIn("not been reviewed", loop.redirect_problem(gs))
        (self.tmp / loop.GOAL_REVIEW).write_text(json.dumps(
            {"hash": loop.goal_hash(), "verdict": "OK"}))
        self.assertEqual(loop.redirect_problem(gs), "")
        self.goal["budgets"]["max_experiments"] = 1
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        (self.tmp / loop.GOAL_REVIEW).write_text(json.dumps(
            {"hash": loop.goal_hash(), "verdict": "OK"}))
        gs = self.run_goal()
        self.assertEqual(len(gs["redirects"]), 1)
        self.assertIn("goal_resumed", self.kinds())
        after = [p for r, p in self.prompts if r == "strategist"][2]
        self.assertIn("changed Goal.md after your redirect", after)
        self.assertTrue(any("The user redirected the goal" in t
                            for _, t in loop.findings_read()["known"]))
        self.assertEqual(len(gs["experiments"]), 1)

    def test_reached_waits_for_the_human_step(self):
        self.ACC = [0.5]
        self.goal["human_display"] = ["the unit's box on the page image",
                                      "the transcription beside it"]
        self.assertEqual(loop.goal_problems(self.goal), [])
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        fails, real = ["the crop shows the whole page, no box"], self.evaluator

        def evaluator(st, prompt):
            if not prompt.startswith("Mode 7"):
                return real(st, prompt)
            self.assertIn("the transcription beside it", prompt)
            (self.tmp / "Evaluation.md").write_text("judged 3 items\n")
            loop.VERDICT.write_text(json.dumps(
                {"verdict": "FAIL", "reason": fails.pop(0)} if fails
                else {"verdict": "PASS", "reason": "box and text shown"}))
        self.evaluator = evaluator
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "reached")
        self.assertEqual(len(gs["experiments"]), 2)      # one more for it
        k = self.kinds()
        self.assertIn("human_step_failed", k)
        self.assertIn("human_step_ok", k)
        second = [p for r, p in self.prompts if r == "strategist"][1]
        self.assertIn("human step FAILED: the crop shows the whole page",
                      second)
        self.assertTrue(any("The human step cannot be done" in t
                            for _, t in loop.findings_read()["open"]))
        rec = Path(gs["experiments"][0]["record"]).stem
        self.assertTrue((self.tmp / "journal" / "raw" / rec /
                         "human-step.md").exists())
        self.assertEqual(loop.goal_problems(
            {**self.goal, "human_display": "a box"})[-1:],
            ["human_display: a list of what the screen must show, or "
             "leave it out"])

    def test_the_close_out_files_backlog_by_kind(self):
        self.goal["budgets"]["max_experiments"] = 1
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        real = self.evaluator

        seen = {}

        def evaluator(st, prompt):
            if prompt.startswith("Mode 4"):     # preview.8: filed first
                seen["prompt"] = prompt
                seen["findings"] = loop.FINDINGS.read_text()
            real(st, prompt)
            v = json.loads(loop.VERDICT.read_text())
            if v.get("verdict") == "PASS":
                v["backlog"] = ["fact: the bench caps at 40 steps",
                                "question: does lr 0.003 transfer?",
                                "debt: report.py repeats a loop"]
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = evaluator
        gs = self.run_goal()
        self.assertIn("the bench caps at 40 steps", seen["findings"])
        self.assertRegex(seen["prompt"], r"audits filed: K\d+, U\d+\. Do "
                                         r"not add these again")
        f = loop.findings_read()
        self.assertTrue(any("the bench caps at 40 steps" in t
                            for _, t in f["known"]))
        self.assertTrue(any("does lr 0.003 transfer?" in t
                            for _, t in f["open"]))
        self.assertFalse(any("report.py" in t for k in ("known", "open")
                             for _, t in f[k]))
        record = (self.tmp / gs["experiments"][0]["record"]).read_text()
        self.assertIn("- [debt] debt: report.py repeats a loop", record)

    def test_a_last_word_reached_whose_human_step_fails_is_unreached(self):
        self.goal["budgets"]["max_experiments"] = 1
        self.goal.pop("reached")
        self.goal["human_display"] = ["the box"]
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))

        def declare(st, prompt):
            loop.STRATEGY.write_text(json.dumps(
                {"decision": "reached", "evidence": "results/e1"}))
            return "done"
        self.script["strategist"] = [lambda st, p: None, declare]
        real = self.evaluator

        def evaluator(st, prompt):
            if prompt.startswith("Mode 7"):
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "FAIL", "reason": "no box on the crop"}))
                return
            real(st, prompt)
        self.evaluator = evaluator
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "unreached")
        self.assertIn("no box on the crop", gs["decision_reason"])

    def test_a_conclusion_one_member_audited_says_so(self):
        real = self.evaluator

        def evaluator(st, prompt):
            real(st, prompt)
            if prompt.startswith("Mode 6"):
                self.assertEqual(loop._FINAL_RESERVE[0], loop.FINAL_RESERVE)
                v = json.loads(loop.VERDICT.read_text())
                v["panel_note"] = "panel degraded to one member (b): 1 abstained"
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = evaluator
        gs = self.run_goal()
        self.assertEqual(loop._FINAL_RESERVE[0], 0.0)
        text = (self.tmp / gs["packet"]).read_text()
        self.assertIn("**One evaluator audited this conclusion**: panel "
                      "degraded to one member (b)", text)

    def test_decisions_only_the_user_can_make_are_numbered(self):
        real = self.evaluator

        def evaluator(st, prompt):
            real(st, prompt)
            if prompt.startswith("Mode 6"):
                v = json.loads(loop.VERDICT.read_text())
                v["decisions"] = ["accept dots-ocr's org from a card link?",
                                  "do 87 cache writes breach the rule?"]
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = evaluator
        gs = self.run_goal()
        text = (self.tmp / gs["packet"]).read_text()
        self.assertIn("## Decisions only you can make", text)
        self.assertIn("- S2: do 87 cache writes breach the rule?", text)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_signoff(["signoff", "caveats",
                                "S1 accepted: the card links the repo"])
        self.assertIn("do not name these decisions", out.getvalue())
        self.assertIn("S2  do 87 cache writes", out.getvalue())
        self.assertNotIn("S1  accept", out.getvalue())


    def test_three_questions_at_most_the_rest_is_disclosed(self):
        real = self.evaluator

        def evaluator(st, prompt):
            real(st, prompt)
            if prompt.startswith("Mode 6"):
                self.assertIn("at most 3 questions", prompt)
                v = json.loads(loop.VERDICT.read_text())
                v["decisions"] = [f"question {k}?" for k in range(1, 6)]
                v["disclosed"] = ["n counts retries once"]
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = evaluator
        (self.tmp / "logs" / "denials.log").write_text(
            "2020-01-01T00:00:00+08:00\tplanner\told\tx\tnet=forbid token=a\n"
            + "".join(f"2099-01-01T00:00:00+08:00\t{r}\tno\tx\tnet={n} "
                      f"token=a\n" for r, n in (("evaluator", "forbid"),
                                                ("planner", "forbid"),
                                                ("evaluator", "core"))))
        gs = self.run_goal()
        text = (self.tmp / gs["packet"]).read_text()
        asked = text[text.index("## Decisions only"):
                     text.index("## Disclosed (nothing to answer)")]
        self.assertEqual(asked.count("\n- S"), 3)
        told = text[text.index("## Disclosed"):text.index("## The chain")]
        for want in ("- question 4?", "- question 5?",
                     "- n counts retries once",
                     "the hook refused 3 call(s) while this goal ran "
                     "(evaluator 2, planner 1), 2 of them on what you "
                     "forbade"):
            self.assertIn(want, told)
        self.assertIn("refused nothing", loop.refusals("3000"))


class TestWhatReachedReads(DriverCase):
    """preview.16: a `source` with a wildcard is the newest finished
    experiment's own file, as its contract names it."""

    def experiment(self, n, outcome, source, **extra):
        rec = f"2026010{n}-000000-modify"
        raw = self.tmp / "journal" / "raw" / rec
        raw.mkdir(parents=True)
        (raw / "Experiment.md").write_text(md_contract("E", {"criteria": [
            {"metric": "acc", "op": ">", "value": 0, "source": source}],
            **extra}))
        return {"n": n, "outcome": outcome, "record": f"journal/{rec}.md"}

    def read(self, exps, *reached):
        return loop.goal_criteria({"reached": list(reached) or [
            {"metric": "acc", "op": ">=", "value": 0.4,
             "source": "results/*/score.json"}]}, {"experiments": exps})

    def test_the_newest_finished_experiment_that_holds_the_number(self):
        for k, body in ((1, {"acc": 0.5}), (2, {"acc": 0.6}),
                        (3, {"acc": 0.7}), (4, {"f1": 1}), (9, {"acc": 1})):
            self.results(body, f"results/e{k}/score.json")
        exps = [self.experiment(1, "done", "results/e1/score.json"),
                self.experiment(2, "answered", "results/e2/score.json"),
                self.experiment(3, "ended", "results/e3/score.json"),
                self.experiment(4, "done", "results/e4/score.json"),
                self.experiment(5, "done", "results/e5/other.json")]
        # 3 ended on a defect, 4 measured something else, nobody answers
        # for e9's file
        c = self.read(exps)[0]
        self.assertEqual((c["source"], c["experiment"]),
                         ("results/e2/score.json", 2))
        self.assertTrue(loop.check_criteria({"criteria": [c]})[0])
        self.assertEqual(self.read([])[0]["source"], "results/*/score.json")
        self.assertFalse(loop.check_criteria({"criteria": self.read([])})[0])
        # a plain path is read as it always was
        fixed = {"metric": "acc", "op": ">=", "value": 0.4,
                 "source": "results/e9/score.json"}
        self.assertEqual(self.read(exps, fixed), [fixed])

    def test_reported_values_come_from_a_file_that_holds_them_all(self):
        self.results({"a": 1, "b": "x"}, "results/e1/s.json")
        self.results({"a": 1}, "results/e2/s.json")
        exps = [self.experiment(1, "done", "results/e1/s.json"),
                self.experiment(2, "done", "results/e2/s.json")]
        c = self.read(exps, loop.norm_criterion(
            {"reports": ["a", "b"], "source": "results/*/s.json"}))[0]
        self.assertEqual(c["experiment"], 1)

    def test_numbers_of_two_experiments_are_asked_about(self):
        self.results({"acc": 0.5}, "results/e1/score.json")
        self.results({"speed": 9}, "results/e2/speed.json")
        exps = [self.experiment(1, "done", "results/e1/score.json"),
                self.experiment(2, "done", "results/e2/speed.json")]
        g = {"reached": [
            {"metric": "acc", "op": ">=", "value": 0.4,
             "source": "results/*/score.json"},
            {"metric": "speed", "op": "<=", "value": 10,
             "source": "results/*/speed.json"}]}
        self.assertIn("come from experiments 1 (results/e1/score.json), 2 ("
                      "results/e2/speed.json): say whether they describe ONE",
                      loop.one_system(g, {"experiments": exps}))
        self.assertEqual(loop.one_system(
            {"reached": g["reached"][:1]}, {"experiments": exps}), "")

    def test_an_experiment_whose_file_matches_is_counted(self):
        loop.GOAL_MD.write_text(md_contract("Goal", {"reached": [
            {"metric": "acc", "op": ">=", "value": 0.4,
             "source": "results/*/score.json"}]}))
        for cfg, want in (
                ({"criteria": [{"source": "results/e1/score.json"}]}, True),
                ({"score": "results/e1/score"}, True),
                ({"criteria": [{"source": "results/e1/x.json"}]}, False)):
            self.assertEqual(loop.is_counted(cfg), want)


class TestGoalChain(GoalWorld):
    """A frozen goal runs as a chain of experiments to its sign-off,
    with no human between."""

    def test_experiments_chain_until_the_goal_is_reached(self):
        gs = self.run_goal()
        self.assertEqual([e["outcome"] for e in gs["experiments"]],
                         ["done", "done"])
        self.assertEqual(gs["phase"], "awaiting_signoff")
        self.assertEqual(gs["decision"], "reached")
        self.assertEqual([r for r, _ in self.prompts].count("strategist"), 2)
        k = self.kinds()
        self.assertIn("approved", k)                 # no gate waits
        self.assertNotIn("approval_request", k)
        self.assertEqual(k.count("experiment_done"), 2)   # a digest each
        self.assertIn("goal_finished", k)
        # Findings grew; the unknown was answered; experiment 2's "new"
        # question became U2, then History
        f = loop.findings_read()
        self.assertEqual([i for i, _ in f["known"]], ["K1", "K2"])
        self.assertIn("answered", dict(f["history"])["U1"])
        self.assertIn("U2", [i for i, _ in f["history"]])
        self.assertTrue(all("source: " in rest for _, rest in f["known"]))
        # each experiment keeps its own spec in its record
        for e in gs["experiments"]:
            raw = self.tmp / "journal" / "raw" / Path(e["record"]).stem
            for name in ("Experiment.md", "Plan.md", "closeout.md"):
                self.assertTrue((raw / name).exists(), f"{raw}/{name}")
        for name in ("Experiment.md", "Plan.md", "loop-state.json"):
            self.assertFalse((self.tmp / name).exists(), name)
        # the final evaluation has its five parts
        text = (self.tmp / gs["packet"]).read_text()
        for part in ("## Answer", "Conclusion audit (Evaluator): carried by",
                     "## What Findings learned", "Known +2", "- K1: acc in",
                     "## For you to inspect (human-effort budget: inspect 2 "
                     "files)", "`results/e2/out.json`",
                     "## The chain of experiments", "## Spend and time",
                     "## Sign-off (yours)"):
            self.assertIn(part, text)

    def test_only_the_closing_audit_may_spend_the_goals_money(self):
        """preview.16: an experiment's own cap killed the audit that
        would have closed it, its bar met."""
        seen, real = {}, self.evaluator

        def evaluator(st, prompt):
            k = "FINAL" if "FINAL evaluation" in prompt else prompt[:6]
            seen.setdefault(k, set()).add(loop._CLOSING[0])
            real(st, prompt)
        self.evaluator = evaluator
        self.run_goal()
        self.assertEqual(seen.pop("FINAL"), {True})
        self.assertEqual(set().union(*seen.values()), {False})

    def test_signoff_in_your_own_words_closes_the_goal(self):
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

    def test_every_generator_dispatch_carries_the_constraints(self):
        loop.GOAL_MD.write_text(md_contract(
            "Goal", self.goal,
            "## Constraints\nNever read bench/train.py's source.\n\n"))
        self.run_goal()
        gen = [p for r, p in self.prompts if r == "generator"]
        self.assertTrue(gen)
        self.assertTrue(all("Never read bench/train.py's source." in p
                            for p in gen))

    def test_the_strategist_is_told_what_an_experiment_costs(self):
        self.ACC = [0.2, 0.2, 0.5]
        self.run_goal()
        second = [p for r, p in self.prompts if r == "strategist"][1]
        self.assertIn("cost $", second)
        self.assertIn("cover the whole range in ONE experiment", second)

    def test_a_finding_is_one_line_and_a_big_file_warns(self):
        f = loop.findings_read()
        loop.findings_add(f, "known", "word " * 300, "r")
        self.assertLessEqual(len(f["known"][0][1].split(" — source:")[0]),
                             loop.FINDING_MAX)
        self.addCleanup(setattr, loop, "FINDINGS_WARN_WORDS",
                        loop.FINDINGS_WARN_WORDS)
        loop.FINDINGS_WARN_WORDS = 10
        self.run_goal()
        self.assertIn("core_doc_oversize", self.kinds())

    def test_human_gate_first_plan_waits_then_resumes(self):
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

    def test_human_gate_a_rejected_plan_ends_that_experiment_only(self):
        self.goal["human_gate"] = "first-plan"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.run_goal()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_human(["reject", "touches", "production"])
        gs = self.run_goal()
        self.assertEqual(gs["experiments"][0]["outcome"], "ended")
        self.assertIn("rejected the first plan: touches production",
                      gs["experiments"][0]["reason"])
        self.assertEqual(gs["decision"], "reached")  # experiment 2 got there


class TestEndings(GoalWorld):
    """How an experiment ends (done, answered, ended) and how a goal
    does (reached, impossible, unreached, a machine that stops)."""

    def test_a_preregistered_outcome_is_answered_not_failed(self):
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

    def test_impossible_needs_an_evaluator_and_a_rejection_goes_back(self):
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

    def test_a_machine_that_cannot_continue_alerts_and_resumes(self):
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

    def test_the_goal_budget_ends_the_chain(self):
        self.goal["budgets"] = {"max_usd": 5, "max_experiments": 4}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        loop.save(loop.GSTATE, dict(loop.load_gstate(self.goal),
                                    spent_usd=5.0))
        gs = self.run_goal()
        self.assertEqual(gs["decision"], "unreached")
        self.assertIn("max_usd", gs["decision_reason"])
        self.assertNotIn("strategist", [r for r, _ in self.prompts])

    def test_a_bad_contract_goes_back_three_times_then_alerts(self):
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


class TestFindings(DriverCase):
    """Findings.md is the driver's to write, in one shape; ids are
    permanent and Ruled out is never moved."""

    def test_the_file_round_trips_with_english_sections(self):
        loop.FINDINGS.write_text(FINDINGS_START)
        f = loop.findings_read()
        self.assertEqual(f["open"][0][0], "U1")
        loop.findings_write(f)
        text = loop.FINDINGS.read_text()
        for h in ("## Known", "## Ruled out", "## Open", "## History"):
            self.assertIn(h, text)

    def test_ruled_out_is_never_moved_and_ids_are_permanent(self):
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

    def test_backlog_lines_become_open_entries_once(self):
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
        self.run_cmd("findings", "add", "known", "acc 0.4", "--source",
                     "journal/a.md")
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


class TestOutcome(DriverCase):
    """classify(): an experiment's outcome from what its run emitted;
    auto_gate(): what could stop a plan stopped it before the gate."""

    def test_classify(self):
        for st, ev, want in (
                ({"phase": "done"}, None, "done"),
                ({}, ("escalate", {"detail": "x", "escalation": "result"}),
                 "answered"),
                ({}, ("escalate", {"detail": "x",
                                   "escalation": "infrastructure"}),
                 "machine"),
                ({}, ("escalate", {"detail": "x", "escalation": "defect"}),
                 "ended"),
                ({}, ("paused", {"detail": "x"}), "paused")):
            loop.EVENTS.unlink(missing_ok=True)
            if ev:
                loop.event(ev[0], **ev[1])
            self.assertEqual(loop.classify(st, 0)[0], want, ev)
        # only this run's events count
        loop.event("escalate", detail="old one", escalation="defect")
        n = len(loop.EVENTS.read_text().splitlines())
        loop.event("experiment_passed", detail="ok")
        self.assertEqual(loop.classify({"phase": "done"}, n)[0], "done")

    def test_auto_gate(self):
        # preview.13: a `CRITERIA CONCERN:` line is no second way to
        # block; a blocker names its check, or it is carry
        (self.tmp / "Evaluation.md").write_text(
            "CRITERIA CONCERN: acc bar has no probe\n"
            "OPEN ASSUMPTION: 2 — x\n")
        for review in ("OK after 0", "cleared with 1 open blocker(s) "
                       "carried (B1 K2)", "no review -- the owner's change"):
            loop.auto_gate({"contract": review}, "plan")
        evs = self.events()
        self.assertNotIn("escalate", [e["event"] for e in evs])
        self.assertEqual([e["gate"] for e in evs
                          if e["event"] == "approved"], ["plan"] * 3)


class TestGoalMachinery(GoalWorld):
    """What the goal's own keys need from the machinery."""

    def test_the_goal_contract_checks_the_new_keys(self):
        bad = " ".join(loop.goal_problems(dict(
            self.goal, forbid_read="bench/train.py", human_gate="always")))
        self.assertIn("forbid_read", bad)
        self.assertIn("human_gate", bad)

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


class TestPanelRules(DriverCase):
    """panel_combine(): the driver's whole judgement of a panel."""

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
                         "samples": [{"path": "p1"}, {"path": "p2"}],
                         "decisions": ["accept the card link?"]}),
            member("b", {"verdict": "REPORTED", "answer": "no",
                         "conclusion_audit": "overclaims",
                         "samples": [{"path": "p1"}, {"path": "p3"}],
                         "decisions": ["accept the card link?",
                                       "weigh 87 cache writes?"]})])
        self.assertEqual(v["decisions"], ["accept the card link?",
                                          "weigh 87 cache writes?"])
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
        self.assertIn("degraded", v["panel_note"])
        self.assertIsNone(loop.panel_combine("contract", [
            member("a", None), member("b", None)])[0])


class TestBlockerEvidence(DriverCase):
    """verify_blocker(): the driver re-checks a blocker's evidence."""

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


class TestGoalReview(GoalWorld):
    """review-goal converges: fixed checks, a consequence, ids the user
    accepts, later rounds on the change only, <= 5 questions."""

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

    def test_start_needs_a_review_of_this_goal(self):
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

    def test_a_long_finding_is_kept_whole(self):
        """preview.15 (retro-20261217 7.1): 48 entries of one project
        were cut at 400 characters without a word."""
        loop.FINDINGS.write_text(FINDINGS_START)
        text = "做法 C 勝過模組式流程。" + "量測細節，" * 120 + "終點 0.698"
        out = self.run_cmd("findings", "add", "known", text)
        f = loop.findings_read()
        fid, entry = f["known"][-1]
        self.assertTrue(entry.startswith("做法 C 勝過模組式流程。"))
        self.assertIn(f"(whole: journal/findings/{fid}.md)", entry)
        self.assertNotIn("0.698", entry)
        self.assertIn(text, (self.tmp / "journal" / "findings"
                             / f"{fid}.md").read_text())
        self.assertIn("Commit both", out)
        self.assertIn("already there",
                      self.run_cmd("findings", "add", "known", text))
        self.assertNotIn("Commit both",
                         self.run_cmd("findings", "add", "open", "short"))
        self.assertEqual(len(list((self.tmp / "journal" / "findings")
                                  .iterdir())), 1)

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

    def test_a_blocker_names_a_check_a_consequence_and_evidence(self):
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

    def test_the_user_accepts_an_item_with_a_reason(self):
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

    def test_an_item_may_be_accepted_after_the_goal_was_edited(self):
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

    def test_a_later_round_reviews_the_change_and_the_open_items(self):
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
        # preview.12: two rounds are bought; a third edit is the user's
        # call, recorded and not reviewed
        self.edit("edited again")
        out = self.review()
        self.assertEqual(len(self.seen), 2)
        self.assertIn("Two review rounds are bought per goal", out)
        self.assertIn("G1 [C3]", out)
        r = self.rec()
        self.assertEqual(r["unreviewed_edits"], 1)
        self.assertEqual(r["hash"], loop.goal_hash())
        self.assertEqual({x["id"]: x["status"] for x in r["items"]},
                         {"G1": "open", "G2": "accepted", "G3": "open"})
        self.assertIn("blocking items", loop.goal_review_problem())
        self.review("--accept", "G1,G3", "fixed by my edit")
        self.assertEqual(loop.goal_review_problem(), "")

    def test_a_new_goal_starts_a_new_review(self):
        self.script["evaluator"] = [
            self.reviewer(blockers=[self.blocker("a")]),
            self.reviewer(blockers=[self.blocker("a", reopens="G1")]),
            self.reviewer()]
        self.review()
        self.edit("one")
        self.assertIn("this was the last round", self.review())
        self.goal["goal"] = "another goal altogether"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        out = self.review()
        self.assertEqual(len(self.seen), 3)
        self.assertIn("goal review round 1: OK", out)
        self.assertEqual(self.rec()["items"], [])

    def test_an_unchanged_goal_is_not_reviewed_again(self):
        self.script["evaluator"] = [self.reviewer(blockers=[
            self.blocker("a")])]
        self.review()
        out = self.review()
        self.assertEqual(len(self.seen), 1)
        self.assertIn("unchanged since review round 1", out)

    def test_re_raising_an_accepted_item_does_not_block(self):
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


class TestPanelRun(DriverCase):
    """A panel runs blind and in parallel, each member in its own
    snapshot; one verdict.json comes back; the snapshots are gone."""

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

