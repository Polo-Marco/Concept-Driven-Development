"""Plan.md: ticket headings and fields, plan_problems(), and the gates
that act on them."""
import json

from harness import DriverCase, OUTPUT_PLAN, PLAN, hook, hook_verdict, loop


PLAN_H2 = PLAN.replace("### ", "## ")     # what the Planner actually wrote


def marked(mark, plan=PLAN):
    """PLAN with ` [ ]` or ` [x]` after both ticket ids."""
    return plan.replace("Step 1:", f"Step 1 {mark}:").replace(
        "Step 2:", f"Step 2 {mark}:")


def done_flags(text):
    return [d for _, _, _, d in loop.tickets(text)]


class TestTickets(DriverCase):
    """tickets() and mark_done(): every heading form a Planner writes,
    and the driver's own `[x]`."""

    def test_heading_forms(self):
        ids = ["Phase 1, Step 1", "Phase 1, Step 2"]
        for text in (PLAN, PLAN_H2, PLAN.replace("### ", "#### "),
                     marked("[ ]")):
            self.assertEqual([i for i, _, _, _ in loop.tickets(text)], ids,
                             text)
            self.assertEqual(done_flags(text), [False, False])
        self.assertEqual(list(loop.tickets(marked("[ ]")))[0][1],
                         "First ticket")
        self.assertEqual(
            list(loop.tickets("# Plan\n\n## Planner Self-Check\ntext\n")), [])
        lead = ("### [ ] Phase 1, Step 1: Setup\n**Boundary:** a\n"
                "### [x] Phase 1, Step 2: Done already\n**Boundary:** b\n"
                "### Phase 1, Step 3 [ ]: Trailing\n**Boundary:** c\n")
        t = list(loop.tickets(lead))
        self.assertEqual([x[0] for x in t], ["Phase 1, Step 1",
                         "Phase 1, Step 2", "Phase 1, Step 3"])
        self.assertEqual([x[1] for x in t], ["Setup", "Done already",
                                             "Trailing"])
        self.assertEqual([x[3] for x in t], [False, True, False])

    def test_a_heading_it_does_not_read_is_named(self):
        """preview.15 (retro-20261217 7.4): `### Phase 2, Step 1 Trial:`
        joined the ticket before it, twice, and cost a replan each."""
        for h in ("### Phase 2, Step 1 Trial: the run", "### Phase 2 Step 1: x",
                  "### **Phase 2, Step 1:** x", "##### Phase 2, Step 1: x",
                  "### Phase 2, Step 1 - the run", "### Phase 2, Step 1:"):
            self.assertEqual(loop.stray_headings(PLAN + h + "\n"), [h], h)
            self.assertTrue(any("is not a ticket heading" in p for p in
                                loop.plan_problems({}, PLAN + h + "\n")), h)
        for text in (PLAN, PLAN_H2, marked("[ ]"), marked("[x]"),
                     "## Phase 2 — the run\n",
                     "### `twocr.e8.trial` (Phase 1, Step 2)\n",
                     "**Depends On:** Phase 1 Step 2\n",
                     "```\n### Phase 2, Step 1 Trial: an example\n```\n"):
            self.assertEqual(loop.stray_headings(text), [], text)

    def test_done_markers(self):
        one = PLAN.replace("### Phase 1, Step 1:", "### Phase 1, Step 1 [x]:")
        got = list(loop.tickets(one))
        self.assertEqual(got[0][0], "Phase 1, Step 1")
        self.assertNotIn("[x]", got[0][1])
        self.assertEqual(done_flags(one), [True, False])
        self.assertEqual(done_flags(marked("[x]")), [True, True])
        # a `- [x]` right under the heading marks it; one in a Spec does not
        self.assertEqual(done_flags(PLAN.replace(
            "First ticket", "First ticket\n- [x] done by hand")),
            [True, False])
        self.assertEqual(done_flags(PLAN.replace(
            "**Boundary:** src/\n", "**Spec:**\n- [x] reuse the loader\n"
            "- [ ] add the writer\n**Boundary:** src/\n", 1)), [False, False])

    def test_mark_done(self):
        todo = PLAN.replace("### Phase 1, Step 1:", "### Phase 1, Step 1 [ ]:")
        done = loop.mark_done(todo, "Phase 1, Step 1")
        self.assertIn("### Phase 1, Step 1 [x]: First ticket", done)
        self.assertNotIn("[ ]", done.split("Step 2")[0])
        self.assertEqual(done_flags(done), [True, False])
        self.assertIn("### Phase 1, Step 2 [x]:",
                      loop.mark_done(PLAN, "Phase 1, Step 2"))
        lead = ("### [ ] Phase 1, Step 1: Setup\n**Boundary:** a\n"
                "### Phase 1, Step 3 [ ]: Trailing\n**Boundary:** c\n")
        p = loop.mark_done(lead, "Phase 1, Step 1")
        self.assertIn("### Phase 1, Step 1 [x]: Setup", p)
        self.assertNotIn("[ ] Phase 1, Step 1", p)
        self.assertTrue(list(loop.tickets(p))[0][3])
        self.assertIn("### Phase 1, Step 3 [x]: Trailing",
                      loop.mark_done(p, "Phase 1, Step 3"))


class TestField(DriverCase):
    """field(): a ticket field, whole, and nothing after it."""

    BODY = ("### Phase 1, Step 6: Run harness\n\n"
            "**Input:** configs/eval.yaml\n"
            "**Monitor Profile:** poll every 5 min\n"
            "- cuda_oom: \"CUDA out of memory\"\n"
            "- stall: no new line for 10 min\n"
            "**Boundary:** src/eval/\n"
            "**Run Command:** uv run pytest 2>&1 | tee logs/latest.log\n")

    def test_fields(self):
        mp = loop.field(self.BODY, "Monitor Profile")
        self.assertIn("cuda_oom", mp)
        self.assertIn("stall", mp)
        self.assertNotIn("Boundary", mp)
        run = "uv run pytest 2>&1 | tee logs/latest.log"
        for body, name, want in (
                (self.BODY, "Input", "configs/eval.yaml"),
                (self.BODY, "Run Command", run),
                (self.BODY, "Trial", ""),
                (self.BODY + "\n### Phase 1, Step 7: Next\n\n**Input:** y\n",
                 "Run Command", run),
                # the next heading of any level ends it
                ("## Phase 1, Step 1: t\n**Trial:** python3 train.py\n\n"
                 "## Planner Self-Check (completed)\n- verified\n",
                 "Trial", "python3 train.py"),
                ("**Trial:** python3 run.py --- --flag\n**Boundary:** src/\n",
                 "Trial", "python3 run.py --- --flag")):
            self.assertEqual(loop.field(body, name), want, (name, body))

    def test_a_horizontal_rule_ends_a_field(self):
        plan = ("# Plan\n\n### Phase 1, Step 3: Trial 2\n"
                "**Trial:** python3 bench/train.py --config configs/b.json\n"
                "\n---\n\n"
                "### Phase 1, Step 4: Report\n"
                "**Boundary:** `configs/lr-0.05.json`\n\n---\n\n"
                "## Global Regression Test Phase\n\nprose\n")
        got = {tid: body for tid, _t, body, _d in loop.tickets(plan)}
        boundary = loop.field(got["Phase 1, Step 4"], "Boundary")
        self.assertEqual(boundary, "`configs/lr-0.05.json`")
        self.assertEqual(loop.trial_command(got["Phase 1, Step 3"]),
                         "python3 bench/train.py --config configs/b.json")
        self.assertEqual(hook_verdict("generator", "Write",
                                      {"file_path": "configs/lr-0.05.json"},
                                      boundary), "allow")

    def test_the_hook_is_handed_the_boundary_the_driver_parsed(self):
        body = ("### Phase 1, Step 1: T\n**Boundary:** \n"
                "- `src/a.py`\n- `tests/test_a.py`\n")
        self.assertEqual(loop.boundary_arg(body), "src/a.py,tests/test_a.py")
        self.assertEqual(loop.boundary_arg(
            "### Phase 1, Step 1: T\n**Boundary:** none (no files)\n"), "none")
        for path, want in (("tests/test_a.py", "allow"),
                           ("src/b.py", "deny")):
            self.assertEqual(hook_verdict("generator", "Write",
                                          {"file_path": path},
                                          loop.boundary_arg(body)), want)


class TestPlanProblems(DriverCase):
    """plan_problems(): what the plan gate refuses before a review is
    bought."""

    def plan(self, boundary, extra="**Run Command:** python3 src/run.py\n"):
        return ("# Plan\n\n### Phase 1, Step 1: T\n"
                f"**Boundary:** {boundary}\n{extra}")

    def problems(self, plan, cfg=None):
        return loop.plan_problems(cfg or self.write_goal(), plan)

    def test_the_evidence_has_one_owner_named_by_file(self):
        two = ("# Plan\n\n### Phase 1, Step 1: Schema module\n"
               "**Boundary:** src/schema.py, results/\n**Run Command:** pytest"
               "\n\n### Phase 1, Step 2: The harness\n"
               "**Boundary:** src/run.py, results/out.json\n"
               "**Run Command:** python3 src/run.py\n")
        p = self.problems(two)
        self.assertEqual(len(p), 1)
        for s in ("2 tickets", "Phase 1, Step 1", "Phase 1, Step 2"):
            self.assertIn(s, p[0])
        p = self.problems(self.plan("src/run.py, results/"))
        self.assertEqual(len(p), 1)
        self.assertIn("Name the file, not the tree", p[0])
        self.assertTrue(self.problems(self.plan("\n- src/a.py\n- results/")))
        for ok in (self.plan("`src/run.py`, `results/out.json`"),
                   # no owner: the driver's trial writes it
                   self.plan("bench/report.py", "**Trial:** python3 "
                             "bench/train.py && python3 bench/report.py\n")):
            self.assertEqual(self.problems(ok), [], ok)

    def test_a_boundary_is_paths_or_none(self):
        cfg = self.write_goal(criteria=[{
            "metric": "m", "op": ">=", "value": 0,
            "source": "results/metrics.json"}])
        prose = ("`configs/lr_0_05.json` — the ONLY file the Generator\n"
                 "writes. `configs/baseline.json` is shipped/immutable and "
                 "never enters\na Boundary (Goal.md Protocol #4); "
                 "`bench/train.py` likewise.")
        p = self.problems(self.plan(prose), cfg)
        self.assertEqual(len(p), 1, p)
        self.assertIn("not a path", p[0])
        for ok in ("`configs/lr_0_05.json`",
                   "src/a.py, `tests/test_a.py`, results/x/",
                   "\n- `src/a.py`\n- `tests/test_a.py`",
                   "none (no files touched)",
                   "none — the Generator writes nothing on this ticket",
                   "`src/a.py`\n\n<!-- reviewed -->",
                   "/home/x/data/pb-judge/p6-report/"):
            self.assertEqual(self.problems(self.plan(ok), cfg), [], ok)
        missing = ("# Plan\n\n### Phase 1, Step 1: Build\n"
                   "**Spec:** write the thing\n**Run Command:** pytest\n")
        p = self.problems(missing)
        self.assertEqual(len(p), 1, p)
        self.assertIn("Boundary", p[0])

    def test_an_entry_is_a_file_or_a_directory(self):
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

    def test_an_output_path_has_no_placeholder(self):
        cfg = self.write_goal(criteria=[{
            "metric": "acc", "op": ">", "value": 0,
            "source": "results/other/out.json"}])

        def out(o):
            return self.plan("src/run.py, results/p4/", f"**Output:** {o}\n")
        p = self.problems(out("`results/p4/smoke_k<k>_g<gmu>.json`"), cfg)
        self.assertEqual(len(p), 1)
        self.assertIn("<k>", p[0])
        for ok in ("results/p4/smoke_k*.json, results/p4/a.json",
                   "results/p4/report.html with a <table> per arm; "
                   "see logs/trial-<n>.log"):
            self.assertEqual(self.problems(out(ok), cfg), [], ok)

    def test_the_overview_is_capped(self):
        def arch(n):
            body = "\n".join(f"- line {i}" for i in range(n))
            (self.tmp / "Architecture.md").write_text(
                f"# Architecture\n\n## Overview\n{body}\n\n## API Surface\n"
                + "\n".join("- api" for _ in range(200)) + "\n")
        arch(12)
        self.assertEqual(loop.overview_lines(
            (self.tmp / "Architecture.md").read_text()), 12)
        self.assertEqual(loop.overview_lines("# A\n\n## Data\nx\n"), 0)
        cfg = self.write_goal()
        arch(loop.OVERVIEW_MAX_LINES + 1)
        self.assertTrue(any("Overview" in p
                            for p in loop.plan_problems(cfg, PLAN)))
        arch(loop.OVERVIEW_MAX_LINES)
        self.assertEqual(loop.plan_problems(cfg, PLAN), [])


class TestCoreDocRatchet(DriverCase):
    """A core file over its cap may only shrink in a plan."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")

    def commit(self, rel, n):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("w " * n)
        loop.sh("git add -A && git commit -q -m base")

    def test_an_over_cap_file_may_only_shrink(self):
        self.commit("Architecture.md", 21000)
        (self.tmp / "Architecture.md").write_text("w " * 21050)
        p = loop.core_doc_growth()
        self.assertEqual(len(p), 1)
        self.assertIn("Architecture.md is 21,050 words", p[0])
        self.assertIn("grew it from 21,000", p[0])
        self.assertTrue(any("may only shrink" in x for x in
                            loop.plan_problems(self.write_goal(),
                                               OUTPUT_PLAN)))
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

    def test_concept_over_its_cap_warns_on_the_gate_banner(self):
        (self.tmp / "Concept.md").write_text("w " * 2600)
        self.assertIn("docs/status.md", loop.concept_oversize())
        self.assertIn("core_doc_oversize",
                      [e["event"] for e in self.events()])
        (self.tmp / "Concept.md").write_text("w " * 100)
        self.assertEqual(loop.concept_oversize(), "")


class TestPlanGates(DriverCase):
    """The driver acting on a plan: an unreadable one is never "all
    done", a refused one is never reviewed, a parsed one is dispatched
    as parsed."""

    NO_TICKETS = "# Plan\n\nJust prose. No tickets the driver can see.\n"
    TWO_OWNERS = ("# Plan\n\n### Phase 1, Step 1: Schema\n"
                  "**Boundary:** src/schema.py, results/\n**Run Command:** x\n"
                  "\n### Phase 1, Step 2: Harness\n"
                  "**Boundary:** src/run.py, results/out.json\n"
                  "**Run Command:** y\n")

    def passing(self, seen=None):
        def fake(_st, role, prompt, boundary="", *a, **k):
            if role == "generator" and seen is not None:
                seen.append(boundary)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok", "evidence": ["x"]}))
            return "done"
        return fake

    def test_iterate_escalates_on_a_plan_with_no_tickets(self):
        (self.tmp / "Plan.md").write_text(self.NO_TICKETS)
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        kinds = [e["event"] for e in self.events()]
        self.assertIn("escalate", kinds)
        self.assertNotIn("all_tickets_done", kinds)
        self.assertNotEqual(st["phase"], "final_eval")
        self.assertEqual(calls, [], "nothing may be spent on this path")

    def test_a_finished_plan_is_all_done(self):
        (self.tmp / "Plan.md").write_text(marked("[x]"))
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        self.assertIn("all_tickets_done", [e["event"] for e in self.events()])
        self.assertEqual(st["phase"], "final_eval")

    def test_planning_stops_before_paying_for_a_review(self):
        for writes in (self.NO_TICKETS, None):        # unreadable, missing
            def planner(_st, role, *a, w=writes, **k):
                if w is not None:
                    (self.tmp / "Plan.md").write_text(w)
                return ""
            loop.claude = planner
            (self.tmp / "Plan.md").unlink(missing_ok=True)
            st = {"phase": "plan", "iteration": 0, "spent_usd": 0.0}
            with self.assertRaises(SystemExit):
                loop.phase_plan(self.write_goal(), st)
            self.assertNotEqual(st.get("phase"), "contract_review")
            self.assertTrue(any(e["event"] == "escalate"
                                for e in self.events()))

    def test_a_refused_plan_is_revised_before_it_is_reviewed(self):
        named = self.TWO_OWNERS.replace("src/schema.py, results/",
                                        "src/schema.py")
        (self.tmp / "Plan.md").write_text(self.TWO_OWNERS)
        calls = []

        def fake(_st, role, prompt, *a, **k):
            calls.append(role)
            if role == "planner":                  # "fixes" the plan
                (self.tmp / "Plan.md").write_text(named)
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return ""
        loop.claude = fake
        st = {}
        loop.phase_contract_review(self.write_goal(), st)
        self.assertEqual(calls, ["planner", "evaluator"])
        self.assertEqual(st["phase"], "gate")
        self.assertTrue(any(e["event"] == "plan_rejected"
                            for e in self.events()))

    def test_a_plan_that_is_never_fixed_escalates_unreviewed(self):
        (self.tmp / "Plan.md").write_text(self.TWO_OWNERS)
        calls = []
        loop.claude = lambda _st, role, *a, **k: (calls.append(role) or "")
        with self.assertRaises(SystemExit):
            loop.phase_contract_review(self.write_goal(), {})
        self.assertNotIn("evaluator", calls)
        esc = [e for e in self.events() if e["event"] == "escalate"][-1]
        self.assertIn("evidence", esc["detail"])

    def test_the_done_marker_keeps_the_heading_level(self):
        (self.tmp / "Plan.md").write_text(PLAN_H2)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})
        loop.claude = self.passing()
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        text = (self.tmp / "Plan.md").read_text()
        self.assertIn("## Phase 1, Step 1 [x]:", text)
        self.assertNotIn("### ", text)
        self.assertEqual(st["phase"], "final_eval")

    def test_the_generator_is_dispatched_with_the_parsed_boundary(self):
        (self.tmp / "Plan.md").write_text(
            "# Plan\n\n### Phase 1, Step 1: T\n**Boundary:**\n"
            "- `src/a.py`\n- `tests/test_a.py`\n")
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})
        seen = []
        loop.claude = self.passing(seen)
        loop.phase_iterate(self.write_goal(), self.iterate_state())
        self.assertEqual(seen, ["src/a.py,tests/test_a.py"])
