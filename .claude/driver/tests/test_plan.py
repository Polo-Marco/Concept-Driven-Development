"""Plan.md: ticket fields, headings, and plan_problems()."""
import json
import os
import subprocess
import sys
import unittest

from harness import DriverCase, HOOK, OUTPUT_PLAN, PLAN, hook, loop


PLAN_H2 = PLAN.replace("### ", "## ")     # what the Planner actually wrote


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

