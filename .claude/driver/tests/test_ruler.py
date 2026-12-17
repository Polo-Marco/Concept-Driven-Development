"""The ruler, the scoreboard and what a goal moves (preview.15)."""
import json
import os
from pathlib import Path

from harness import (DriverCase, GoalWorld, loop, md_contract)
import ruler

SCORER = """import json, sys
from pathlib import Path
acc = float((Path(sys.argv[1]) / "acc.txt").read_text())
print("scoring", sys.argv[1])
print(json.dumps({"acc": acc, "cells": 40, "ok": True, "note": "x"}))
"""
R = {"command": "python3 scripts/score.py {out}", "main": "acc",
     "better": "higher", "noise": 0.02}


class RulerCase(DriverCase):

    def setUp(self):
        super().setUp()
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "score.py").write_text(SCORER)

    def out(self, name, acc):
        d = self.tmp / "outs" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "acc.txt").write_text(str(acc))
        return f"outs/{name}"

    def set(self, **over):
        p = self.tmp / ".claude" / "cdd.json"
        p.write_text(json.dumps({"language": "Deutsch",
                                 "ruler": {**R, **over}}))

    def board(self):
        return ruler.board(loop.ruler_cfg(), self.tmp)


class TestRuler(RulerCase):

    def test_what_makes_one(self):
        self.assertEqual(ruler.problems(R), [])
        for over, want in (({"command": "python3 s.py"}, "holding {out}"),
                           ({"main": ""}, "ruler.main"),
                           ({"better": "more"}, "ruler.better"),
                           ({"noise": -1}, "ruler.noise"),
                           ({"noise": None}, "ruler.noise"),
                           ({"files": "a"}, "ruler.files"),
                           ({"kind": 1}, "unknown key 'kind'")):
            self.assertIn(want, " ".join(ruler.problems({**R, **over})))
        self.assertIn("an object", ruler.problems("python3 s.py")[0])
        self.set(noise="small")                # the project file refuses it
        self.assertIn("ruler.noise", " ".join(loop.project_cfg_problems()))
        self.assertEqual(loop.ruler_cfg(), {})

    def test_it_reads_the_numbers_the_command_prints(self):
        self.assertEqual(ruler.run(R, self.out("a", 0.5), self.tmp),
                         ({"acc": 0.5, "cells": 40}, ""))
        self.assertIn("scoring outs/a",
                      (self.tmp / "logs" / "ruler.log").read_text())
        for body, want in (("import sys; sys.exit('no refs')",
                            "exited 1 (logs/ruler.log) no refs"),
                           ("print('acc 0.5')", "printed no JSON object"),
                           ("print('{\"cells\": 3}')", "no number `acc`"),
                           ("print('{\"acc\": NaN}')", "no number `acc`")):
            (self.tmp / "scripts" / "score.py").write_text(body)
            nums, why = ruler.run(R, "outs/a", self.tmp)
            self.assertEqual(nums, {})
            self.assertIn(want, why)

    def test_scores_compare_only_under_the_same_ruler(self):
        self.set(files=["refs.json"])
        (self.tmp / "refs.json").write_text("[1]")
        r = loop.ruler_cfg()
        self.assertEqual(ruler.files(r, self.tmp),
                         ["refs.json", "scripts/score.py"])
        k = ruler.key(r, self.tmp)
        self.assertEqual(ruler.key({**r, "noise": 0.5}, self.tmp), k)
        self.assertNotEqual(ruler.key({**r, "main": "cells"}, self.tmp), k)
        loop.score_out(self.out("a", 0.5), "one", "hand")
        self.assertEqual(self.board()["best"]["value"], 0.5)
        (self.tmp / "refs.json").write_text("[2]")        # other references
        self.assertIsNone(self.board()["best"])
        self.assertIn("1 row(s) of an earlier ruler do not compare",
                      self.run_cmd("ruler"))

    def test_better_is_past_the_noise(self):
        best = {"value": 0.50}
        for v, hi, lo in ((0.53, "better", "worse"), (0.47, "worse", "better"),
                          (0.519, "same", "same"), (0.481, "same", "same")):
            self.assertEqual(ruler.verdict(v, best, R), hi)
            self.assertEqual(ruler.verdict(v, best, {**R, "better": "lower"}),
                             lo)
        self.assertEqual(ruler.verdict(0.1, None, R), "first")

    def test_the_user_sets_it_and_scores_the_simplest_way(self):
        (self.tmp / ".claude" / "cdd.json").write_text(
            '{"language": "Deutsch"}')
        self.assertIn("this project has no ruler",
                      self.dies(self.run_cmd, "ruler"))
        self.assertIn("ruler.noise", self.dies(
            self.run_cmd, "ruler", "set", "--main=acc", "--", "python3",
            "scripts/score.py", "{out}"))
        self.assertIn("--files: no file refs.json", self.dies(
            self.run_cmd, "ruler", "set", "--main=acc", "--noise=0.02",
            "--files=refs.json", "--", "python3 scripts/score.py {out}"))
        out = self.run_cmd("ruler", "set", "--main=acc", "--noise=0.02", "--",
                           "python3", "scripts/score.py", "{out}")
        self.assertIn("made of: scripts/score.py", out)
        cfg = loop.project_cfg()
        self.assertEqual((cfg["language"], cfg["ruler"]), ("Deutsch", R))
        self.out("a", 0.24)
        out = self.run_cmd("ruler", "score", "--as=simplest",
                           "whole page, one model", "outs/a")
        self.assertIn("#1 acc 0.24 -- first (simplest): whole page", out)
        self.out("b", 0.65)
        self.run_cmd("ruler", "score", "ours", "outs/b")
        self.out("c", 0.9)
        self.run_cmd("ruler", "score", "--as=ceiling", "by hand", "outs/c")
        b = self.board()
        self.assertEqual((b["simplest"]["value"], b["best"]["value"],
                          b["best"]["verdict"], b["ceiling"]["value"]),
                         (0.24, 0.65, "better", 0.9))   # not the best: a limit
        out = self.run_cmd("ruler")
        self.assertIn("simplest 0.24 (#1 whole page, one model) · best 0.65 "
                      "(#2 ours) · ceiling 0.9", out)
        for args in (("ruler", "score", "x", "outs/none"),
                     ("ruler", "score", "x", "/etc"),
                     ("ruler", "score", "--as=best", "x", "outs/a"),
                     ("ruler", "score", "outs/a"), ("ruler", "reset")):
            self.dies(self.run_cmd, *args)
        (self.tmp / "outs" / "b" / "acc.txt").write_text("broken")
        with self.assertRaises(SystemExit):
            self.run_cmd("ruler", "score", "broken", "outs/b")
        self.assertEqual(ruler.rows(self.tmp)[-1]["verdict"], "failed")
        self.assertEqual(self.board()["best"]["value"], 0.65)

    def test_a_loop_role_changes_neither_the_ruler_nor_its_rows(self):
        self.set()
        self.out("a", 0.5)
        os.environ["CDD_ROLE"] = "generator"
        self.addCleanup(os.environ.pop, "CDD_ROLE", None)
        for args in (("ruler", "set", "--main=x", "--noise=0", "--", "{out}"),
                     ("ruler", "score", "x", "outs/a")):
            self.assertIn("the ruler is the user's",
                          self.dies(self.run_cmd, *args))
        self.assertIn("no simplest scored yet", self.run_cmd("ruler"))

    def test_a_script_git_does_not_keep_is_named(self):
        loop.sh("git init -q . && git config user.name t && git config "
                "user.email t@t && echo work/ > .gitignore && git add -A && "
                "git commit -qm a")
        (self.tmp / "work").mkdir()
        (self.tmp / "work" / "try.py").write_text("")
        self.assertEqual(ruler.unkept_scripts(
            "python3 work/try.py --data work/d.json {out}", self.tmp),
            ["work/try.py"])
        self.assertEqual(ruler.unkept_scripts(
            "python3 scripts/score.py {out} no/such.py", self.tmp), [])


class TestVoid(RulerCase):

    def test_a_row_taken_off_stops_being_what_others_are_worse_than(self):
        self.set()
        for k, acc in enumerate((0.24, 1.0, 0.66, 0.65), 1):
            loop.score_out(self.out(str(k), acc), f"way {k}", "trial",
                           "simplest" if k == 1 else "")
        self.assertEqual([x["verdict"] for x in self.board()["rows"]],
                         ["first", "better", "worse", "worse"])
        loop.void_rows([{"n": 2, "why": "reads refs.json"}, {"n": 3},
                        {"n": 9, "why": "not a trial of this session"}, "x"],
                       [{"n": 2}, {"n": 3}], "20261217-pair")
        b = self.board()
        self.assertEqual([x["verdict"] for x in b["rows"]],
                         ["first", "void", "better", "same"])
        self.assertEqual((b["best"]["n"], b["best"]["value"]), (3, 0.66))
        out = self.run_cmd("ruler")
        self.assertIn("#2 acc no score -- void: way 2 [reads refs.json]", out)
        self.assertNotIn("earlier ruler", out)       # a void is no row
        self.assertEqual(ruler.next_n(self.tmp), 5)


class TestTheDriverScores(GoalWorld):
    """preview.16 (journal/retro-20261217-twaiocrv2.md, problem 5): an
    experiment names the directory it fills. The driver runs the ruler on
    it, writes the numbers and books the row; `reached` reads them from
    the experiment's own file and nothing has to publish them."""

    def setUp(self):
        super().setUp()
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "score.py").write_text(SCORER)
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"ruler": R}))
        self.base = self.tmp / "outs" / "simple"
        self.base.mkdir(parents=True)
        (self.base / "acc.txt").write_text("0.1")
        loop.score_out("outs/simple", "the simplest way", "hand", "simplest")
        self.goal["moves"] = {"metric": "acc", "from": 0.1}
        self.goal["reached"][0]["source"] = "results/*/out.json"
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        real = self.write_experiment

        def scored(k, *a, **over):
            real(k, *a, **{"score": f"results/e{k}/out", "criteria": [
                {"metric": "n", "op": ">=", "value": 1, "probe": "by "
                 "construction: nothing ran writes 0",
                 "source": f"results/e{k}/ran.json"},
                {"reports": ["acc", "cells"],
                 "source": f"results/e{k}/out.json"}], **over})
        self.write_experiment = scored
        self.script["generator"] = [self.generate] * 4

    def generate(self, _st, _prompt):
        k = self.n()
        d = self.tmp / "results" / f"e{k}" / "out"
        d.mkdir(parents=True)
        (d / "acc.txt").write_text(str(self.ACC[k - 1]))
        self.results({"n": 1}, f"results/e{k}/ran.json")
        self.results({"acc": 0.99}, f"results/e{k}/out.json")   # forged
        return "done"

    def rows(self):
        return ruler.rows(self.tmp)

    def test_the_goal_reads_what_the_driver_scored(self):
        self.assertEqual(loop.moves_problems(self.goal), [])
        gs = self.run_goal()
        self.assertEqual((gs["phase"], gs["decision"], len(gs["experiments"])),
                         ("awaiting_signoff", "reached", 2))
        self.assertEqual(json.loads((self.tmp / "results/e2/out.json")
                                    .read_text()), {"acc": 0.5, "cells": 40})
        r = self.rows()
        self.assertEqual([(x["value"], x["verdict"]) for x in r],
                         [(0.1, "first"), (0.2, "better"), (0.5, "better")])
        self.assertEqual((r[2]["by"], r[2]["what"], r[2]["out"]),
                         (Path(gs["experiments"][1]["record"]).stem,
                          "measure acc 2", "results/e2/out"))
        text = (self.tmp / gs["packet"]).read_text()
        self.assertIn(">= 0.4 wanted; 0.5 now (results/e2/out.json)", text)
        self.assertIn("- experiment 2: #3 acc 0.5 -- better: measure acc 2",
                      text)
        # who is told: the Strategist how, the Planner and the review that
        # no ticket owns the file, the close-out the number
        for role, want in (("strategist", '`"score": "results/<experiment>/'
                                          'out"`'),
                           ("planner", "NO ticket writes or owns `results/e1/"
                                       "out.json`"),
                           ("evaluator", "NO ticket writes or owns")):
            self.assertIn(want, next(p for r_, p in self.prompts
                                     if r_ == role))
        close = [p for _, p in self.prompts if p.startswith("Mode 4")]
        self.assertIn('"acc": 0.2', close[0])
        self.assertIn("best 0.1 (#1", close[0])

    def test_an_experiment_that_ended_leaves_no_number(self):
        real, self.ACC = self.evaluator, [0.5, 0.45]

        def evaluator(st, prompt):
            real(st, prompt)
            if "FINAL evaluation" in prompt and self.n() == 1:
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE", "reason": "it read the answers"}))
        self.evaluator = evaluator
        gs = self.run_goal()
        self.assertEqual([e["outcome"] for e in gs["experiments"]],
                         ["ended", "done"])
        self.assertEqual([x["verdict"] for x in self.rows()],
                         ["first", "failed", "better"])
        self.assertIn("the experiment ended: final eval: it read",
                      self.rows()[1]["why"])
        self.assertIn("0.45 now (results/e2/out.json)",
                      (self.tmp / gs["packet"]).read_text())

    def test_a_missed_bar_meets_an_evaluator_before_the_final_gate(self):
        """The ticket that filled the directory is audited, though two
        more wait, and is told what reads red: it can replan."""
        self.ACC = [0.2, 0.2]
        real = self.write_experiment
        self.write_experiment = lambda k, *a, **o: real(
            k, *a, **{"evaluation_cadence": "milestone", "criteria": [
                {"metric": "n", "op": ">=", "value": 1, "probe": "by "
                 "construction: x", "source": f"results/e{k}/ran.json"},
                {"metric": "acc", "op": ">=", "value": 0.4, "probe": "#1 "
                 "acc 0.1", "source": f"results/e{k}/out.json"},
                {"metric": "m", "op": ">=", "value": 1, "probe": "by "
                 "construction: x", "source": f"results/e{k}/trial.json"}],
                **o})

        def plan(_st, _prompt):
            (self.tmp / "Plan.md").write_text("# Plan\n" + "".join(
                f"\n### Phase 1, Step {k}: s{k}\n**Output:** a{k}.txt\n"
                f"**Boundary:** a{k}.txt, results/e1/{b}\n"
                for k, b in ((1, "x"), (2, "out"), (3, "ran.json"))))
            return "planned"

        def step(k):
            def run(_st, _prompt):
                (self.tmp / f"a{k}.txt").write_text("x")
                if k == 2:
                    self.generate(None, None)
                return "done"
            return run
        self.script["planner"] = [plan]
        self.script["generator"] = [step(1), step(2)]
        real_eval = self.evaluator

        def evaluator(st, prompt):
            real_eval(st, prompt)
            if prompt.startswith("Mode 2"):
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "ESCALATE", "reason": "no gain",
                     "escalation_kind": "result"}))
        self.evaluator = evaluator
        self.goal["budgets"]["max_experiments"] = 1
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        gs = self.run_goal()
        audits = [p for _, p in self.prompts if p.startswith("Mode 2")]
        self.assertEqual(len(audits), 1)
        self.assertIn("for ticket 'Phase 1, Step 2'", audits[0])
        self.assertIn("read RED after it: FAIL acc >= 0.4 [results/e1/"
                      "out.json] (actual=0.2; threshold not met)", audits[0])
        self.assertNotIn("trial.json", audits[0])     # not written yet
        self.assertEqual(gs["experiments"][0]["outcome"], "answered")
        self.assertEqual(self.rows()[-1]["value"], 0.2)

    def test_it_is_scored_when_the_output_changed(self):
        runs = []
        real = ruler.run
        self.addCleanup(setattr, ruler, "run", real)
        ruler.run = lambda *a: runs.append(a[1]) or real(*a)
        cfg, st = {"score": "results/e1/out/"}, {}
        loop.score_experiment(cfg, st)                  # nothing there yet
        d = self.tmp / "results" / "e1" / "out"
        d.mkdir(parents=True)
        loop.score_experiment(cfg, st)                  # an empty directory
        self.assertEqual(runs, [])
        (d / "acc.txt").write_text("0.3")
        for _ in range(3):
            loop.score_experiment(cfg, st)
        self.assertEqual(runs, ["results/e1/out"])
        (d / "acc.txt").write_text("broken")
        loop.score_experiment(cfg, st)
        self.assertEqual(len(runs), 2)
        self.assertIn("the ruler exited 1", json.loads(
            (self.tmp / "results/e1/out.json").read_text())["error"])

    def test_the_contract_names_a_directory_of_its_own(self):
        def bad(score, *crit):
            return " ".join(loop.score_problems(
                {"score": score, "criteria": list(crit)}))
        self.assertEqual(bad("results/e1/out"), "")
        self.assertEqual(loop.score_problems({}), [])
        for x in ("", "/", ".", "../x", "/etc", 3, ["a"]):
            self.assertIn("a path inside the project", bad(x), x)
        self.assertIn("criteria read f1 from results/e1/out.json, and the "
                      "ruler prints only acc, cells", bad(
                          "results/e1/out", {"reports": ["f1", "acc"],
                                             "source": "results/e1/out.json"},
                          {"metric": "z", "source": "results/e1/x.json"}))
        (self.tmp / "results" / "e1" / "out").mkdir(parents=True)
        self.assertIn("results/e1/out\n", self.dies(
            loop.evidence_gate, {"score": "results/e1/out"}))
        (self.tmp / ".claude" / "cdd.json").write_text("{}")
        self.assertIn("this project has no ruler", bad("results/e1/out"))

    def test_no_ticket_may_write_what_it_is_measured_with(self):
        def gate(boundary, head="### Phase 1, Step 1: a"):
            return " ".join(loop.plan_problems(
                {"criteria": []}, f"# Plan\n\n{head}\n**Boundary:** "
                                  f"{boundary}\n"))
        self.assertIn("Phase 1, Step 1 may write `scripts/score.py`, which "
                      "the project's ruler is made of", gate("scripts/"))
        self.assertIn("scripts/score.py", gate("src/a.py, scripts/score.py"))
        self.assertEqual(gate("src/a.py, scripts/other.py"), "")
        self.assertEqual(gate("scripts/", "### [x] Phase 1, Step 1: a"), "")
        self.goal["moves"] = {"ruler": "a ruler that also reads stamps"}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.assertEqual(gate("scripts/"), "")


class TestMoves(RulerCase):
    """A goal says which number it moves, or what it delivers."""

    def bad(self, moves, reached=(), **over):
        g = {"goal": "g", "reached": [
            {"metric": m, "op": ">=", "value": v, "source": "results/f.json"}
            for m, v in reached], **over}
        if moves is not None:
            g["moves"] = moves
        return " ".join(loop.moves_problems(g))

    def test_each_answer_is_checked_against_what_is_written_down(self):
        self.assertIn("a goal says which number it moves", self.bad(None))
        self.assertIn("holds one of", self.bad(
            {"none": "x", "ruler": "two answers"}))
        self.assertEqual(self.bad({"none": "把舊流程拆掉，不動數字"}), "")
        self.assertIn("one whole sentence", self.bad({"none": "no"}))
        self.assertEqual(self.bad({"ruler": "label values on 600 pages"}), "")
        (self.tmp / "Concept.md").write_text(
            "# 方向\n\n交付三件事：測試集\nv0、資料管線、報告。\n")
        self.assertEqual(self.bad({"deliverable": "測試集 v0"}), "")
        self.assertIn("Concept.md does not say `a faster loader`",
                      self.bad({"deliverable": "a faster loader"}))

    def test_a_number_needs_a_ruler_the_simplest_way_and_where_it_is(self):
        m, hit = {"metric": "acc", "from": 0.24}, [("acc", 0.7)]
        self.assertIn("the project has no ruler", self.bad(m, hit))
        self.set()
        self.assertIn("not one of `reached`", self.bad(m, [("f1", 0.7)]))
        self.assertIn("no simplest way to compare with", self.bad(m, hit))
        loop.score_out(self.out("a", 0.24), "simplest", "hand", "simplest")
        self.assertEqual(self.bad(m, hit), "")
        self.assertEqual(self.bad({"metric": "acc", "from": 0.25}, hit), "")
        for was in (0.4, None, "0.24"):
            self.assertIn("is not a number the scoreboard holds",
                          self.bad({"metric": "acc", "from": was}, hit))
        self.assertIn("the ruler prints no `f1`", self.bad(
            {"metric": "f1", "from": 0.1}, [("f1", 0.7)]))
        self.assertEqual(self.bad({"metric": "cells", "from": 40},
                                  [("cells", 60)]), "")


    def test_a_number_a_row_already_holds_needs_the_users_reason(self):
        """preview.16: one way stood at 1.0 and a goal was repairing the
        design, at 0.15. The user says what the goal adds, or it is not
        one."""
        self.set()
        for name, acc, mark in (("a", 0.24, "simplest"), ("b", 0.9, ""),
                                ("c", 0.3, ""), ("d", 0.95, "ceiling")):
            loop.score_out(self.out(name, acc), f"way {name}", "trial", mark)
        m = {"metric": "acc", "from": 0.3}
        self.assertIn("already holds what this goal wants: #2 acc 0.9 -- "
                      "better: way b. What does the goal add",
                      self.bad(m, [("acc", 0.8)]))
        self.assertIn("way b", self.bad(m, [("acc", 0.8), ("acc", 0.9)]))
        self.assertEqual(self.bad(m, [("acc", 0.8), ("acc", 0.92)]), "")
        self.assertEqual(self.bad(m, [("acc", 0.92)]), "")  # not the ceiling
        self.assertIn("way b", self.bad({**m, "why": "no"}, [("acc", 0.8)]))
        self.assertEqual(self.bad(
            {**m, "why": "在沒看過的資料上再量一次"}, [("acc", 0.8)]), "")
        self.assertEqual(self.bad({"metric": "cells", "from": 40},
                                  [("cells", 0.5)]), "")    # not the decider


class TestARivalTurnsUp(GoalWorld):

    def test_the_strategist_is_told_to_ask(self):
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "score.py").write_text(SCORER)
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"ruler": R}))
        for name, acc, mark in (("a", 0.1, "simplest"), ("b", 0.9, "")):
            (self.tmp / "outs" / name).mkdir(parents=True)
            (self.tmp / "outs" / name / "acc.txt").write_text(str(acc))
            loop.score_out(f"outs/{name}", f"way {name}", "trial", mark,
                           command=f"run {name}")
        self.goal["moves"] = {"metric": "acc", "from": 0.1}

        def told(**gs):
            return loop.strategist_prompt(self.goal, {
                "spent_usd": 0, "experiments": [], **gs}, "")
        self.assertIn("!! The scoreboard already holds what this goal wants, "
                      "by another way than yours: #2 acc 0.9 -- better: way "
                      "b (`run b`)", told())
        self.assertIn("write the `redirect` that asks", told())
        self.goal["moves"]["why"] = "the stages can be debugged one by one"
        self.assertNotIn("!!", told())
        self.assertIn("a row had it already: the stages can be debugged",
                      loop.moves_line(self.goal))
        self.goal["moves"].pop("why")
        # the goal's own experiment made it: nothing to ask
        loop.score_out("outs/b", "ours", "20260101-000000-modify",
                       nums={"acc": 0.95})
        self.assertNotIn("!!", told(experiments=[
            {"n": 1, "title": "t", "outcome": "done",
             "record": "journal/20260101-000000-modify.md"}]))


class TestTheNumberIsReadFirst(GoalWorld):

    def test_a_goal_that_says_nothing_is_not_reviewed_or_started(self):
        self.goal.pop("moves")
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.assertIn("moves: a goal says which number",
                      self.dies(self.run_cmd, "review-goal"))
        self.assertIn("moves: a goal says which number",
                      self.dies(self.run_cmd, "start", "--no-push"))
        # a goal already running when the driver was upgraded goes on
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "awaiting_signoff")
        self.assertNotIn("What it moved",
                         (self.tmp / gs["packet"]).read_text())

    def test_the_page_the_status_and_the_final_evaluation_open_with_it(self):
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "score.py").write_text(SCORER)
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"ruler": R}))
        for name, acc, mark in (("a", 0.2, "simplest"), ("b", 0.3, "")):
            (self.tmp / "outs" / name).mkdir(parents=True)
            (self.tmp / "outs" / name / "acc.txt").write_text(str(acc))
            loop.score_out(f"outs/{name}", f"way <{name}>", "hand", mark)
        self.goal["moves"] = {"metric": "acc", "from": 0.3}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.assertEqual(loop.moves_problems(self.goal), [])
        gs = self.run_goal()
        line = ("acc: 0.3 when the goal began -> >= 0.4 wanted; 0.5 now "
                "(results/best.json)")
        text = (self.tmp / gs["packet"]).read_text()
        self.assertIn(line, text)
        self.assertIn("simplest 0.2 (#1 way <a>) · best 0.3 (#2 way <b>)",
                      text)
        self.assertLess(text.index("## What it moved"),
                        text.index("## Answer"))
        self.assertTrue(self.run_cmd("status").startswith(
            f"number    {line}\n"))
        page = (self.tmp / "views" / "status.html").read_text()
        self.assertLess(page.index("The number"),
                        page.index("Where the goal stands"))
        self.assertIn("way &lt;b&gt;", page)
        prompt = next(p for r, p in self.prompts if r == "strategist")
        self.assertIn("The project's ruler: `python3 scripts/score.py {out}`",
                      prompt)

    def test_a_goal_that_builds_the_ruler_says_what_comes_next(self):
        self.goal["moves"] = {"ruler": "label values on sixty pages"}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        gs = self.run_goal()
        self.assertIn("- builds the ruler: label values on sixty pages",
                      (self.tmp / gs["packet"]).read_text())
        self.assertIn("no ruler yet", (self.tmp / "views" /
                                       "status.html").read_text())
        out = self.run_cmd("signoff", "accept", "good")
        self.assertIn("`loop.py ruler set`", out)
