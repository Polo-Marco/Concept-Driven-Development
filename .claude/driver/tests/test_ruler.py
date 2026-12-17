"""The ruler, the scoreboard and what a goal moves (preview.15)."""
import json
import os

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
