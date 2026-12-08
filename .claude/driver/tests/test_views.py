"""The owner's design, example and status page (8.4.0-preview.9)."""
import json
import time

from harness import DriverCase, GoalWorld, loop

DESIGN = """# Design -- toy

What the system does now.

| Component | Now | Why | Status |
|---|---|---|---|
| harness | one script writes acc to results | K1 | decided |
| metric | exact match or F1 | undecided | open |
| report | a PDF report | later | deferred |

Notes below the table are prose.
"""


class TestDesign(DriverCase):

    def write(self, text=DESIGN):
        (self.tmp / "Design.md").write_text(text)

    def test_no_design_is_no_problem(self):
        self.assertEqual(loop.design_problems(), [])
        self.assertEqual(loop.design_state(), [])

    def test_rows_are_read_from_the_component_table(self):
        self.write()
        rows = loop.design_rows()
        self.assertEqual([r["component"] for r in rows],
                         ["harness", "metric", "report"])
        self.assertEqual(rows[0]["now"], "one script writes acc to results")
        self.assertEqual(loop.design_problems(), [])

    def test_a_status_the_owner_cannot_set_is_refused(self):
        self.write(DESIGN.replace("| decided |", "| built |")
                   + "\n")
        bad = " ".join(loop.design_problems())
        self.assertIn("'built' is not one of open | decided | deferred", bad)
        self.write(DESIGN.replace("| metric |", "| Harness |"))
        self.assertIn("two rows are named", " ".join(loop.design_problems()))
        self.write("# Design\n\nprose only\n")
        self.assertIn("no table", " ".join(loop.design_problems()))

    def test_one_page_counts_cjk_characters(self):
        self.assertEqual(loop.design_size("三個模型 agree on text"), 7)
        self.write(DESIGN + "字" * loop.DESIGN_CAP)
        self.assertIn("over its cap", " ".join(loop.design_problems()))

    def test_start_and_check_refuse_an_unusable_design(self):
        self.write_goal()
        self.write(DESIGN.replace("| open |", "| maybe |"))
        self.assertIn("Design.md is not usable",
                      self.dies(self.run_cmd, "check"))

    def test_built_is_the_drivers_mark_and_an_edited_row_loses_it(self):
        self.write()
        done = loop.apply_design(
            [{"component": "Harness", "evidence": "scripts/run.sh ran"},
             {"component": "metric", "evidence": "it is open"},
             {"component": "report", "evidence": "deferred"},
             {"component": "harness"}, "junk"], "rec-1")
        self.assertEqual(done, ["harness"])
        state = {r["component"]: r for r in loop.design_state()}
        self.assertEqual(state["harness"]["built"]["record"], "rec-1")
        self.assertIsNone(state["metric"]["built"])
        self.assertEqual(loop.design_pending(), [])
        self.assertEqual(loop.design_prompt(), "")
        # the owner changes what the row says: it is to be built again
        self.write(DESIGN.replace("one script writes acc",
                                  "two scripts write acc"))
        self.assertEqual([r["component"] for r in loop.design_pending()],
                         ["harness"])
        self.assertIn("harness: two scripts", loop.design_prompt())
        # and a row the owner takes back is not built either
        self.write(DESIGN.replace("| K1 | decided |", "| K1 | open |"))
        self.assertIsNone(loop.design_state()[0]["built"])


class TestExample(DriverCase):

    def script(self, body):
        d = self.tmp / "scripts"
        d.mkdir(exist_ok=True)
        (d / "example.sh").write_text("#!/usr/bin/env bash\n" + body + "\n")

    def test_no_example_is_missing(self):
        ex = loop.run_example()
        self.assertEqual(ex["status"], "missing")
        self.assertIn("scripts/example.sh", ex["detail"])

    def test_it_runs_and_must_leave_its_page(self):
        self.script("mkdir -p views && echo '<p>one input</p>' "
                    "> views/example.html && echo ran")
        ex = loop.run_example()
        self.assertEqual(ex["status"], "ok", ex)
        self.assertIn("ran", (self.tmp / "logs" / "example.log").read_text())
        self.script("echo nothing written")
        (self.tmp / "views" / "example.html").unlink()
        ex = loop.run_example()
        self.assertEqual(ex["status"], "failed")
        self.assertIn("did not write views/example.html", ex["detail"])

    def test_a_page_from_an_earlier_run_does_not_count(self):
        (self.tmp / "views").mkdir()
        page = self.tmp / "views" / "example.html"
        page.write_text("old")
        old = time.time() - 600
        import os
        os.utime(page, (old, old))
        self.script("true")
        self.assertEqual(loop.run_example()["status"], "failed")

    def test_a_failing_example_says_why(self):
        self.script("echo 'KeyError: stage3' >&2; exit 3")
        ex = loop.run_example()
        self.assertEqual(ex["status"], "failed")
        self.assertIn("exited 3", ex["detail"])
        self.assertIn("KeyError: stage3", ex["detail"])

    def test_it_is_killed_at_its_limit(self):
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"example_timeout_s": 0.3}))
        self.assertEqual(loop.project_cfg_problems(), [])
        self.script("sleep 30")
        t0 = time.time()
        ex = loop.run_example()
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(ex["status"], "failed")
        self.assertIn("was killed", ex["detail"])
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"example_timeout_s": "soon"}))
        self.assertIn("example_timeout_s", " ".join(loop.project_cfg_problems()))

    def test_the_view_command_needs_no_goal(self):
        self.script("mkdir -p views && echo hi > views/example.html")
        out = self.run_cmd("view")
        self.assertIn("views/status.html", out)
        self.assertIn("example: ok", out)
        page = (self.tmp / "views" / "status.html").read_text()
        self.assertIn("No Design.md here", page)
        self.assertIn('href="example.html"', page)
        self.assertEqual((self.tmp / "views" / ".gitignore").read_text(), "*\n")

    def test_the_pages_are_not_history(self):
        self.assertIn("/views/", loop.DRIVER_IGNORED)


class TestOwnerViewsInAGoal(GoalWorld):

    def test_a_close_out_marks_what_is_built_and_writes_the_page(self):
        (self.tmp / "Design.md").write_text(DESIGN)
        base = self.evaluator

        def closing(st, prompt):
            base(st, prompt)
            if prompt.startswith("Mode 4"):
                v = json.loads(loop.VERDICT.read_text())
                v["design"] = [
                    {"component": "harness",
                     "evidence": "results/e1/out.json written by the run"},
                    {"component": "metric", "evidence": "not decided"}]
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = closing
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "awaiting_signoff")
        # the Strategist was told of the design and the missing example
        first = next(p for r, p in self.prompts if r == "strategist")
        self.assertIn("Design.md is the owner's decided design", first)
        self.assertIn("Decided and not built yet: harness", first)
        self.assertIn("The owner's example is missing", first)
        # the first close-out was asked about the pending row, and only
        # the decided one was marked
        mode4 = [p for r, p in self.prompts
                 if r == "evaluator" and p.startswith("Mode 4")]
        self.assertIn("Design.md rows decided and not built yet", mode4[0])
        self.assertNotIn("not built yet", mode4[1])
        marks = json.loads((self.tmp / "journal" / "design.json").read_text())
        self.assertEqual(list(marks), ["harness"])
        self.assertEqual(gs["experiments"][0]["design_built"], ["harness"])
        self.assertEqual(gs["experiments"][1]["design_built"], [])
        # a later Strategist no longer hears of it
        later = [p for r, p in self.prompts if r == "strategist"][-1]
        self.assertNotIn("Decided and not built yet", later)
        # the page shows it, and says the goal waits for the owner
        page = (self.tmp / "views" / "status.html").read_text()
        self.assertIn(">built<", page)
        self.assertIn("results/e1/out.json written by the run", page)
        self.assertIn("Waiting for you", page)
        self.assertIn("no example yet", page)
        self.assertIn("acc measured (2)", page)
        # the digest names the page
        self.assertIn("example_missing", self.kinds())
        logs = [self.tmp / "events.jsonl"] + list(
            (self.tmp / "journal" / "raw").glob("*/events.jsonl"))
        done = [json.loads(x) for f in logs if f.exists()
                for x in f.read_text().splitlines()
                if '"experiment_done"' in x]
        self.assertTrue(done)
        self.assertTrue(all("views/status.html" in e["detail"]
                            and "(example missing)" in e["detail"]
                            for e in done))

    def test_a_project_without_a_design_runs_as_before(self):
        gs = self.run_goal()
        self.assertEqual(gs["phase"], "awaiting_signoff")
        mode4 = [p for r, p in self.prompts
                 if r == "evaluator" and p.startswith("Mode 4")]
        self.assertTrue(all("Design.md rows" not in p for p in mode4))
        self.assertFalse((self.tmp / "journal" / "design.json").exists())
        self.assertIn("No Design.md here",
                      (self.tmp / "views" / "status.html").read_text())


class TestCounted(GoalWorld):
    """preview.11: a panel reviews the contract and the first green of a
    counted experiment only."""

    def test_counted_is_declared_or_read_off_the_goals_sources(self):
        self.write_experiment(1)
        cfg = loop.experiment_cfg()
        self.assertFalse(loop.is_counted(cfg))
        self.write_experiment(1, counted=True)
        cfg = loop.experiment_cfg()
        self.assertEqual(loop.contract_problems(cfg), [])
        self.assertTrue(loop.is_counted(cfg))
        self.write_experiment(1, criteria=[{
            "metric": "acc", "op": ">", "value": 0,
            "probe": "by construction: no run writes 0",
            "source": "results/best.json"}])
        self.assertTrue(loop.is_counted(loop.experiment_cfg()))

    def test_an_uncounted_contract_goes_to_the_single_evaluator(self):
        points = []
        real = loop.evaluator_verdict

        def spy(st, prompt, tier="", point=""):
            points.append((prompt[:6], point))
            return real(st, prompt, tier=tier, point=point)
        self.addCleanup(setattr, loop, "evaluator_verdict", real)
        loop.evaluator_verdict = spy
        self.run_goal()
        by_mode = dict(points)
        self.assertEqual(by_mode["Mode 1"], "")
        self.assertEqual(by_mode["Mode 6"], "conclusion")
