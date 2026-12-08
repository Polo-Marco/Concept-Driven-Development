"""preview.13: units of three kinds. A question is the Strategist's; the
owner's change and run skip it and the contract review."""
import json

from harness import DriverCase, GoalWorld, loop

DESIGN = """# Design

| Component | Now | Why | Status |
|---|---|---|---|
| judge | a second model rules when two readers disagree | owner | decided |
| layout | cut the page into blocks first | owner | open |
| export | write docx | owner | deferred |
"""


def plan(contract, tickets):
    return ("# Plan\n\n## Contract\n```json\n" + json.dumps(contract)
            + "\n```\n\n" + tickets)


CHANGE_TICKET = ("### Phase 1, Step 1: add the judge\n"
                 "**Boundary:** src/judge.py\n")
RUN_TICKET = ("### Phase 1, Step 1: convert every page\n"
              "**Trial:** python3 scripts/convert.py --out results/r1\n"
              "**Boundary:** results/r1/summary.json, results/r1/pages/\n")
RUN_CRITERIA = [
    {"metric": "n_pages", "op": ">=", "value": 1,
     "probe": "by construction: nothing ran writes 0",
     "source": "results/r1/summary.json"},
    {"reports": ["n_pages", "n_failed"], "source": "results/r1/summary.json"}]


class Units(GoalWorld):
    """GoalWorld, with the events kept as they fire: two experiments in
    one second share a record name, and the second's raw copy replaces
    the first's."""

    def setUp(self):
        super().setUp()
        self.fired, real = [], loop.event
        self.addCleanup(setattr, loop, "event", real)
        loop.event = lambda kind, **kw: (self.fired.append(kind),
                                         real(kind, **kw))[1]


class TestTheQueueTakesAKind(GoalWorld):

    def test_a_change_and_a_run_are_queued_with_their_kind(self):
        self.run_cmd("next", "--change", "add a judge after recognition")
        out = self.run_cmd("next", "--run", "--usd=5", "convert every pdf")
        self.assertIn("1. add a judge after recognition, change", out)
        self.assertIn("2. convert every pdf, run, $5", out)
        self.run_cmd("next", "which cut reads best?")
        self.assertEqual([(r.get("kind"), r.get("usd"))
                          for r in loop.queue_read()],
                         [("change", None), ("run", 5.0), (None, None)])

    def test_what_the_flags_refuse(self):
        for argv, why in (
                (("next", "--change", "--run", "x"), "not both"),
                (("next", "--usd=5", "x"), "caps a --change or a --run"),
                (("next", "--change", "--usd=0", "x"), "a number > 0"),
                (("next", "--run"), "say what")):
            self.assertIn(why, self.dies(self.run_cmd, *argv), argv)
        self.assertEqual(loop.queue_read(), [])


class TestAChange(Units):

    def setUp(self):
        super().setUp()
        (self.tmp / "Design.md").write_text(DESIGN)

    def one_change(self, contract=None, tickets=CHANGE_TICKET):
        self.run_cmd("next", "--change", "add a judge after recognition")
        c = {"design": ["judge"]} if contract is None else contract

        def planner(st, prompt):
            (self.tmp / "Plan.md").write_text(plan(c, tickets))
            return "done"

        def generator(st, prompt):
            (self.tmp / "src").mkdir(exist_ok=True)
            (self.tmp / "src" / "judge.py").write_text("def judge(): ...\n")
            return "done"
        self.script["planner"] = [planner]
        self.script["generator"] = [generator]

    def test_it_skips_the_strategist_and_the_contract_review(self):
        self.one_change()
        gs = self.run_goal()
        e = gs["experiments"][0]
        self.assertEqual((e["kind"], e["outcome"], e["answers"]),
                         ("change", "done", None))
        self.assertEqual(e["from_owner"], "add a judge after recognition")
        first = [(r, p) for r, p in self.prompts][:5]
        self.assertEqual([r for r, _ in first],
                         ["planner", "generator", "evaluator", "evaluator",
                          "evaluator"])
        self.assertIn("the owner's CHANGE, not an experiment", first[0][1])
        self.assertIn("NO review will read your plan", first[0][1])
        # the last ticket's audit, then the closing audit of the diff
        self.assertTrue(first[2][1].startswith("Mode 2 -- evaluation"))
        self.assertIn("CLOSING audit of the owner's change", first[3][1])
        self.assertIn("the owner's words not done", first[3][1])
        # the close-out is asked for facts, not for an answer
        self.assertTrue(first[4][1].startswith("Mode 4"))
        self.assertIn("It was the owner's change, not a question",
                      first[4][1])
        self.assertNotIn("MUST say what happened", first[4][1])
        self.assertNotIn("Mode 1", " ".join(p for _, p in first))
        kinds = self.fired
        self.assertIn("plan_gate_ok", kinds)
        self.assertNotIn("contract_ok", kinds[:kinds.index("plan_gate_ok")])
        self.assertNotIn("strategist",
                         [r for r, _ in self.prompts[:5]])
        # then the Strategist chooses again, as before
        self.assertEqual(gs["experiments"][1]["kind"], "question")
        self.assertEqual(gs["phase"], "awaiting_signoff")

    def test_the_driver_writes_its_contract_from_the_owners_words(self):
        self.run_cmd("next", "--change", "--usd=7",
                     "add a judge\n after  recognition")
        g = loop.read_contract(loop.GOAL_MD)
        gs = loop.load_gstate(g)
        self.assertEqual(loop.phase_strategize(g, gs), "experiment")
        self.assertEqual(self.prompts, [])
        text = loop.EXPERIMENT.read_text()
        self.assertIn("> add a judge after recognition", text)
        c = loop.read_contract(loop.EXPERIMENT)
        self.assertEqual((c["kind"], c["type"], c["criteria"]),
                         ("change", "modify", []))
        self.assertEqual(c["words"], "add a judge after recognition")
        self.assertEqual(c["budgets"], {"max_usd": 7.0, "max_replans": 1})
        self.assertEqual(loop.queue_read(), [])
        self.assertEqual(loop.unit_kind(loop.experiment_cfg()), "change")

    def test_without_a_cap_it_may_spend_what_the_goal_has_left(self):
        g = loop.read_contract(loop.GOAL_MD)
        gs = dict(loop.load_gstate(g), spent_usd=60.0)
        for usd, want in ((None, 40.0), (500, 40.0), (5, 5)):
            loop.write_owner_unit(g, gs, {"kind": "run", "text": "x",
                                          "usd": usd})
            self.assertEqual(loop.read_contract(loop.EXPERIMENT)
                             ["budgets"]["max_usd"], want)

    def test_the_plans_contract_becomes_the_units(self):
        crit = [{"metric": "tests_failed", "op": "==", "value": 0,
                 "probe": "ran it: 0 of 12 fail today",
                 "source": "results/judge/tests.json"}]
        self.one_change({"design": ["Judge"], "criteria": crit,
                         "evaluation_cadence": "final-pass"})
        g = loop.read_contract(loop.GOAL_MD)
        gs = loop.load_gstate(g)
        loop.phase_strategize(g, gs)
        loop.begin_experiment(g, gs)
        cfg, st = loop.experiment_cfg(), loop.load_state()
        loop.phase_plan(cfg, st)
        loop.review_plan(cfg, st)
        self.assertEqual(st["phase"], "gate")
        self.assertIn("no review -- the owner's change", st["contract"])
        self.assertIn("1 bar(s)", st["contract"])
        self.assertEqual(cfg["criteria"], crit)
        on_disk = loop.read_contract(loop.EXPERIMENT)
        self.assertEqual(on_disk["criteria"], crit)
        self.assertEqual(on_disk["evaluation_cadence"], "final-pass")
        self.assertEqual(on_disk["budgets"]["max_replans"], 1)
        self.assertNotIn("models", on_disk)
        # a replan's block replaces the last one's fields
        loop.compile_unit({"design": []})
        self.assertEqual(loop.read_contract(loop.EXPERIMENT)["criteria"], [])

    def refusals(self, contract, tickets=CHANGE_TICKET, text=None):
        cfg = dict(loop.experiment_cfg() or {}, kind="change", type="modify",
                   budgets={"max_usd": 5}, models=dict(loop.DEFAULT_MODELS))
        body = plan(contract, tickets) if text is None else text
        fields, problems = loop.plan_contract(body, "change")
        if problems:
            return " | ".join(problems)
        cfg.update({"criteria": [], **fields})
        return " | ".join(loop.unit_problems(cfg, body, True))

    def test_what_the_gate_refuses_in_a_change(self):
        for contract, why in (
                ({}, "Contract `design`: the Component of each"),
                ({"design": ["judge", "ocr"]}, "names 'ocr', which is no row"),
                ({"design": ["export"]}, "the owner DEFERRED"),
                ({"design": [], "budgets": {"max_usd": 99}},
                 "sets budgets: the owner's words"),
                ({"design": [], "criteria": [
                    {"metric": "n", "op": ">=", "value": 0,
                     "source": "results/c/n.json"}]},
                 "every criterion only reports a value")):
            self.assertIn(why, self.refusals(contract), contract)
        self.assertIn("opens with a `## Contract` section",
                      self.refusals(None, text="# Plan\n\n" + CHANGE_TICKET))
        self.assertIn("not valid JSON", self.refusals(
            None, text="# Plan\n\n## Contract\n```json\n{design}\n```\n"))
        for ok in ({"design": []}, {"design": ["judge", "Layout"]}):
            self.assertEqual(self.refusals(ok), "", ok)

    def test_a_refusal_goes_back_to_the_planner_and_costs_nothing(self):
        self.one_change({"design": ["ocr"]})

        def fixed(st, prompt):
            self.assertIn("names 'ocr', which is no row", prompt)
            (self.tmp / "Plan.md").write_text(
                plan({"design": []}, CHANGE_TICKET))
            return "done"
        self.script["planner"].append(fixed)
        gs = self.run_goal()
        self.assertEqual(gs["experiments"][0]["outcome"], "done")
        self.assertEqual(self.fired.count("plan_rejected"), 1)

    def test_a_question_is_untouched(self):
        self.assertEqual(loop.unit_kind({"type": "modify"}), "question")
        self.assertEqual(loop.unit_kind({"kind": "sweep"}), "question")
        self.assertIn("criteria: must be a non-empty list",
                      " ".join(loop.contract_problems(
                          {"criteria": [], "type": "modify"})))
        gs = self.run_goal()
        self.assertTrue(all(e["kind"] == "question"
                            for e in gs["experiments"]))
        self.assertIn("Mode 1", " ".join(p for _, p in self.prompts))


class TestARun(Units):

    TRACKED = ["src/convert.py", "results/old/summary.json", "README.md"]

    def setUp(self):
        super().setUp()
        real = loop.sh
        self.addCleanup(setattr, loop, "sh", real)

        def sh(cmd, *a, **k):
            if cmd == "git ls-tree -r --name-only abc123":
                class B:
                    stdout = "src/convert.py\n"
                return B()
            if cmd == "git ls-files":
                class R:
                    stdout = "\n".join(self.TRACKED) + "\n"
                return R()
            return real(cmd, *a, **k)
        loop.sh = sh

    def refusals(self, contract, tickets=RUN_TICKET, base=""):
        cfg = dict(kind="run", type="experiment", budgets={"max_usd": 5},
                   models=dict(loop.DEFAULT_MODELS), criteria=[])
        body = plan(contract, tickets)
        fields, problems = loop.plan_contract(body, "run")
        if problems:
            return " | ".join(problems)
        cfg.update(fields)
        cfg["criteria"] = [loop.norm_criterion(c) for c in cfg["criteria"]]
        return " | ".join(loop.unit_problems(cfg, body, not base, base)
                          + loop.plan_problems(cfg, body))

    def test_what_the_gate_refuses_in_a_run(self):
        self.assertEqual(self.refusals({"criteria": RUN_CRITERIA}), "")
        self.assertIn("criteria: must be a non-empty list",
                      self.refusals({"criteria": []}))
        self.assertIn("every criterion only reports a value",
                      self.refusals({"criteria": RUN_CRITERIA[1:]}))
        self.assertIn("`design` belongs to a change", self.refusals(
            {"criteria": RUN_CRITERIA, "design": []}))
        self.assertIn("none here has one", self.refusals(
            {"criteria": RUN_CRITERIA},
            "### Phase 1, Step 1: convert\n**Boundary:** results/r1/\n"))
        for boundary, hit in (("src/", "src/convert.py"),
                              ("results/old/", "results/old/summary.json"),
                              ("results/r1/pages/, README.md", "readme.md")):
            got = self.refusals(
                {"criteria": RUN_CRITERIA},
                RUN_TICKET.replace("results/r1/pages/", boundary))
            self.assertIn(f"reaches the tracked file `{hit}`", got, boundary)
            self.assertIn("loop.py next --change", got)
        # what a run already wrote is its own on a replan, not stale
        self.results({"metrics": {}}, "results/r1/summary.json")
        self.assertIn("criteria sources already exist",
                      self.refusals({"criteria": RUN_CRITERIA}))

    def test_a_replan_may_name_what_the_run_itself_wrote(self):
        # tracked NOW (the first ticket's commit), not when the run began
        old = RUN_TICKET.replace("results/r1/pages/", "results/old/")
        self.assertIn("reaches the tracked file", self.refusals(
            {"criteria": RUN_CRITERIA}, old))
        self.assertEqual(self.refusals(
            {"criteria": RUN_CRITERIA}, old, base="abc123"), "")
        self.assertIn("reaches the tracked file `src/convert.py`",
                      self.refusals({"criteria": RUN_CRITERIA},
                                    RUN_TICKET.replace("results/r1/pages/",
                                                       "src/"), base="abc123"))

    def test_a_boundary_entry_is_read_literally(self):
        for entry in ("results/r1/launches/lr-{0.003,0.01}.log",
                      "results/r1/launches/lr-*.log", "results/r1/p?.txt"):
            got = self.refusals(
                {"criteria": RUN_CRITERIA},
                RUN_TICKET.replace("results/r1/pages/", entry))
            self.assertIn("is a glob or a brace expansion", got, entry)

    def test_one_audit_at_the_end_and_what_to_open_first(self):
        self.run_cmd("next", "--run", "convert every pdf in data/")

        def planner(st, prompt):
            self.assertIn("the owner's RUN, not an experiment", prompt)
            self.assertIn("tracked when the run began", prompt)
            self.assertIn("read literally", prompt)
            (self.tmp / "Plan.md").write_text(
                plan({"criteria": RUN_CRITERIA}, RUN_TICKET))
            return "done"

        def trial(tid, body, st, cfg, attempt):
            self.results({"metrics": {"n_pages": 40, "n_failed": 2}},
                         "results/r1/summary.json")
            self.results("page 7", "results/r1/p7.txt")
            return True
        real = loop.run_trial
        self.addCleanup(setattr, loop, "run_trial", real)
        loop.run_trial = trial
        base = self.evaluator

        def closing(st, prompt):
            base(st, prompt)
            if prompt.startswith("Mode 4"):
                v = json.loads(loop.VERDICT.read_text())
                v["inspect"] = [
                    {"path": "results/r1/p7.txt", "why": "one of 2 failures"},
                    {"path": "results/r1/gone.txt", "why": "not on disk"},
                    {"path": "../outside.txt", "why": "not in the project"}]
                loop.VERDICT.write_text(json.dumps(v))
        self.evaluator = closing
        self.script["planner"] = [planner]
        self.script["generator"] = [lambda st, prompt: "done"]
        gs = self.run_goal()
        e = gs["experiments"][0]
        self.assertEqual((e["kind"], e["outcome"]), ("run", "done"))
        self.assertEqual(e["inspect"], [{"path": "results/r1/p7.txt",
                                         "why": "one of 2 failures"}])
        mine = [(r, p) for r, p in self.prompts][:4]
        self.assertEqual([r for r, _ in mine],
                         ["planner", "generator", "evaluator", "evaluator"])
        self.assertIn("CLOSING audit of the owner's run", mine[2][1])
        self.assertIn("do not PASS or fail on quality", mine[2][1])
        self.assertIn("should open FIRST", mine[3][1])
        self.assertIn("open first: results/r1/p7.txt",
                      self.run_cmd("status"))

    def test_the_record_and_the_final_evaluation_say_whose_it_was(self):
        self.assertEqual(loop.unit_label({"kind": "run"}), "your run")
        self.assertEqual(loop.unit_label({"kind": "question",
                                          "answers": "U3"}), "answers U3")
        self.assertEqual(loop.unit_label({"answers": "U3", "from_owner": "x"}),
                         "answers U3, set by you")
        self.assertIn("up to 5 outputs", loop.closeout_ask({"kind": "run"}))
        self.assertNotIn("inspect", loop.closeout_ask({"kind": "change"}))
        self.assertIn('"answer": {"id": "U3"',
                      loop.closeout_ask({"answers": "U3"}))


class TestThePageSaysWhoseItWas(DriverCase):

    def test_a_run_lists_what_to_open_first(self):
        import views
        page = views.status_html({
            "title": "t", "queue": ["add a judge (change)", "which cut?"],
            "goal": {"facts": [("phase", "experiment")]},
            "experiments": [
                {"n": 1, "title": "run: convert every pdf", "kind": "run",
                 "outcome": "done", "summary": "40 pages, 2 failed",
                 "inspect": [{"path": "results/r1/p7.txt",
                              "why": "one of <2> failures"}]},
                {"n": 2, "title": "which cut reads best", "kind": "question",
                 "outcome": "answered", "summary": "by block"}]})
        self.assertIn('open first:</span> <a href="../results/r1/p7.txt">',
                      page)
        self.assertIn("one of &lt;2&gt; failures", page)
        self.assertEqual(page.count('<span class="pill off">yours</span>'), 1)

    def test_the_queue_on_the_page_names_the_kind(self):
        loop.queue_write([{"text": "add a judge", "kind": "change", "usd": 5},
                          {"text": "which cut?"}])
        d = loop.status_view_data({}, {}, {"status": "missing", "detail": ""})
        self.assertEqual(d["queue"], ["add a judge (change, $5)",
                                      "which cut?"])
