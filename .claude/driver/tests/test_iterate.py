"""The ticket loop: verdicts, retries, gates, adjudication, dead
sessions, audits, carry, pause, and the state file."""
import contextlib
import io
import json
import os
import shutil
import types
from pathlib import Path

from harness import (
    DriverCase, FakeClock, LiveRunCase, OUTPUT_PLAN, PLAN, VALID_GOAL, loop)


TDD_PLAN = """# Plan

### Phase 1, Step 1: Writer with tests
**Output:** src/writer.py
**Test Contract:**
- test_writes: input -> writes results/out.json
**Boundary:** src/, results/out.json
**Run Command:** python3 src/writer.py 2>&1 | tee logs/latest.log
"""

THREE = PLAN + "\n### Phase 1, Step 3: Third ticket\n**Boundary:** src/third/\n"

TRIAL_PLAN = """# Plan

### Phase 1, Step 1: Only ticket
**Boundary:** src/
**Trial:** exit 1
"""


def cap_or(v):
    """A verdict that declines a retry-cap extension, else `v`."""
    return lambda p: {"verdict": "ESCALATE", "reason": "cap"} \
        if "retry-cap" in p else v


class IterateCase(DriverCase):
    PLAN_TEXT = PLAN

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(self.PLAN_TEXT)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})

    def iterate(self, st=None, **goal):
        st = self.iterate_state() if st is None else st
        loop.phase_iterate(self.write_goal(**goal), st)
        return st

    def kinds(self):
        return [e["event"] for e in self.events()]

    def gen_prompts(self, calls):
        return [p for r, p in calls if r == "generator"]

    def audits(self, calls):
        return [p for r, p in calls if r == "evaluator"
                and "Mode 2" in p and "FINAL" not in p]


class TestStateMachine(IterateCase):
    """PASS, RETRY, REPLAN, ESCALATE and the final gate."""

    def test_pass_marks_and_commits_each_ticket(self):
        self.script()
        st = self.iterate()
        self.assertEqual(st["phase"], "final_eval")
        self.assertEqual((self.tmp / "Plan.md").read_text().count("[x]"), 2)
        self.assertEqual(self.kinds().count("ticket_done"), 2)
        self.assertNotIn("attempt", loop.load(loop.STATE, {}))

    def test_a_pass_that_did_not_reach_git_escalates(self):
        loop.git_commit = lambda msg: ""
        self.script()
        st = self.iterate()
        self.assertNotIn("[x]", (self.tmp / "Plan.md").read_text())
        self.assertIn("escalate", self.kinds())
        self.assertNotEqual(st.get("phase"), "final_eval")

    def test_a_regression_is_a_retry_with_its_evidence_and_no_model(self):
        def gen(n):
            self.results({"metrics": {"acc": 0.0 if n == 1 else 0.5}})
        self.script(generator=gen)
        self.iterate(self.iterate_state(
            criteria_green=["acc@results/out.json"]),
            evaluation_cadence="final-pass")
        self.assertIn("regression", self.kinds())
        rows = [r for r in self.ledger()
                if "regression" in str(r.get("reason"))]
        self.assertEqual(rows[0]["verdict"], "RETRY")
        self.assertIn("acc", rows[0]["evidence"][0])

    def test_final_pass_still_checks_and_records_criteria(self):
        self.results({"metrics": {"acc": 0.0}})
        loop.claude = lambda *a, **k: "done"
        self.iterate(evaluation_cadence="final-pass")
        self.assertTrue(self.ledger())
        self.assertTrue(all("criteria" in r for r in self.ledger()))

    def test_the_budget_stops_before_the_next_ticket(self):
        loop.claude = lambda *a, **k: "done"
        self.iterate(self.iterate_state(iteration=1),
                     budgets={"max_iterations": 1, "max_usd": 10})
        self.assertTrue(any("budget exhausted" in str(e.get("detail"))
                            for e in self.events()))

    def test_a_replan_is_an_event_naming_its_reason(self):
        (self.tmp / "Evaluation.md").write_text("# findings")
        loop.flush_pregate = lambda what: "deadbee"
        why = "approach exhausted: lr=0.5 ruled out"
        self.script([{"verdict": "REPLAN", "reason": why},
                     lambda p: {"verdict": "OK" if "contract review" in p
                                else "PASS", "reason": why}])
        self.iterate()
        replans = [e for e in self.events() if e["event"] == "replan"]
        self.assertIn("exhausted", replans[0]["detail"])
        self.assertEqual(replans[0].get("n"), 1)

    def test_the_final_gate_reads_criteria_then_buys_provenance(self):
        self.results({"metrics": {"acc": 0.0}})
        calls = self.script()
        st = {}
        loop.phase_final(self.write_goal(), st)
        self.assertEqual(calls, [], "no Evaluator call on a failed gate")
        self.assertNotEqual(st.get("phase"), "done")
        self.results({"metrics": {"acc": 0.5}})
        loop.phase_final(self.write_goal(), st)
        self.assertEqual(st["phase"], "done")
        self.assertIn("PROVENANCE", calls[0][1])

    def test_an_escalation_says_what_kind_it_was(self):
        for kind, want in (("result", "result"), ("vibes", None)):
            loop.EVENTS.unlink(missing_ok=True)
            self.script([{"verdict": "ESCALATE", "evidence": [],
                          "reason": "stop rule fired",
                          "escalation_kind": kind}])
            self.iterate()
            e = [e for e in self.events() if e["event"] == "escalate"][-1]
            self.assertEqual(e.get("escalation"), want)
        loop.EVENTS.unlink()
        self.script([{"verdict": "ESCALATE", "evidence": [],
                      "reason": "stop rule fired",
                      "escalation_kind": "result"}])
        self.iterate()
        rec = loop.write_journal(self.write_goal(), loop.load(loop.STATE, {}))
        self.assertIn("escalations: 1 (result 1)", rec.read_text())


class TestCommits(DriverCase):
    """git_commit() is checked; the plan phase's files get their own
    `plan(loop):` commit at the gate."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")
        loop.ensure_gitignore()      # as main() does, before any commit
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A && git commit -q -m base")

    def test_a_commit_returns_a_new_sha_or_nothing(self):
        (self.tmp / "a.txt").write_text("2")
        head = loop.sh("git rev-parse HEAD").stdout.strip()
        sha = loop.git_commit("feat: change")
        self.assertTrue(sha)
        self.assertFalse(head.startswith(sha))
        self.assertNotIn("commit_failed", [e["event"] for e in self.events()])
        self.assertEqual(loop.git_commit("feat: noop"), "")
        h = self.tmp / ".git" / "hooks" / "pre-commit"
        h.parent.mkdir(parents=True, exist_ok=True)
        h.write_text("#!/bin/sh\nexit 1\n")
        h.chmod(0o755)
        (self.tmp / "a.txt").write_text("3")
        self.assertEqual(loop.git_commit("feat: refused"), "")
        self.assertIn("commit_failed", [e["event"] for e in self.events()])

    def test_pregate_artifacts_get_their_own_commit(self):
        head = loop.sh("git rev-parse HEAD").stdout.strip()
        self.assertEqual(loop.flush_pregate("plan approved"), "")  # clean
        self.assertEqual(loop.sh("git rev-parse HEAD").stdout.strip(), head)
        (self.tmp / "Plan.md").write_text("### Phase 1, Step 1: X\n")
        (self.tmp / "Evaluation.md").write_text("audit\n")
        self.assertTrue(loop.flush_pregate("plan approved"))
        msg = loop.sh("git log -1 --pretty=%B").stdout
        self.assertTrue(msg.startswith("plan(loop): plan approved"))
        self.assertIn("Plan.md", msg)
        self.assertIn("plan_committed", [e["event"] for e in self.events()])
        (self.tmp / "src.py").write_text("x = 1\n")
        loop.git_commit("feat(loop): Phase 1, Step 1")
        touched = loop.sh(
            "git show --stat --name-only --pretty= HEAD").stdout.split()
        self.assertEqual(touched, ["src.py"])


class TestRetries(LiveRunCase):
    """A retry carries why; a session that changed nothing twice is not
    bought a third; the retry cap is adjudicated once."""

    def iterate(self, st=None, **goal):
        st = st or self.fresh_state()
        self.results({"metrics": {"acc": 0.5}})
        loop.phase_iterate(self.write_goal(**goal), st)
        return st

    def writes(self, n):
        (self.tmp / f"gen{n}.txt").write_text("x")

    def test_the_next_attempt_is_told_why_the_last_failed(self):
        calls = self.script([{"verdict": "RETRY", "evidence": [
            "rows=2, expected 1"], "reason": "aggregate-check.json is stale"},
            {"verdict": "RETRY", "reason": "just no"}, self.PASS],
            generator=self.writes)
        self.iterate()
        p = [p for r, p in calls if r == "generator"]
        self.assertNotIn("attempt", p[0].split("Ticket log")[0].lower())
        self.assertIn("attempt 2", p[1])
        self.assertIn("aggregate-check.json is stale", p[1])
        self.assertIn("rows=2, expected 1", p[1])
        self.assertIn("just no", p[2])
        self.assertIn("(none)", p[2])

    def test_a_second_no_op_escalates_instead_of_buying_a_third(self):
        calls = self.script([cap_or({"verdict": "RETRY", "reason": "stale"})])
        self.iterate()
        self.assertEqual([r for r, _ in calls].count("generator"), 2)
        self.assertIn("no_op_session", [e["event"] for e in self.events()])
        self.assertEqual(self.ledger()[-1]["verdict"], "ESCALATE")

    def test_a_session_that_wrote_or_relaunched_keeps_three_attempts(self):
        for plan, gen in ((PLAN, self.writes), (TRIAL_PLAN, None)):
            loop.EVENTS.unlink(missing_ok=True)
            (self.tmp / "Plan.md").write_text(plan)
            calls = self.script([cap_or({"verdict": "RETRY",
                                         "reason": "stale"})], generator=gen)
            self.iterate()
            self.assertEqual([r for r, _ in calls].count("generator"), 3)
            self.assertNotIn("no_op_session",
                             [e["event"] for e in self.events()])

    def cap(self, cap_verdict, pass_on=None):
        loop.flush_pregate = lambda what: "deadbee"

        def evaluator(prompt):
            gens = sum(r == "generator" for r, _ in calls)
            if "retry-cap" in prompt:
                return cap_verdict
            if "Mode 1" in prompt:
                return {"verdict": "OK"}
            if pass_on and gens >= pass_on:
                return self.PASS
            return {"verdict": "RETRY", "reason": f"defect {gens}",
                    "evidence": []}
        calls = self.script([evaluator], generator=self.writes)
        st = self.iterate()
        return [p for r, p in calls if r == "generator"], calls, st

    def test_the_cap_buys_one_adjudication_carrying_the_ledger(self):
        gens, calls, st = self.cap({"verdict": "RETRY", "evidence": [],
                                    "reason": "converging: fix the import"},
                                   pass_on=4)
        caps = [p for r, p in calls if r == "evaluator" and "retry-cap" in p]
        self.assertEqual(len(caps), 1)
        for needle in ("attempt 1: RETRY -- defect 1",
                       "attempt 3: RETRY -- defect 3"):
            self.assertIn(needle, caps[0])
        self.assertEqual(len(gens), 5, "4 attempts on ticket 1, then 2")
        self.assertIn("fix the import", gens[3])
        self.assertIn("attempt 4", gens[3])
        self.assertEqual(st["phase"], "final_eval")
        self.assertTrue([r for r in self.ledger() if r.get("cap_adjudicated")])

    def test_what_the_cap_adjudicator_can_say(self):
        for verdict, n_gens, said in (
                ({"verdict": "RETRY", "reason": "again"}, 4, "defect 4"),
                ({"verdict": "ESCALATE", "reason": "the goal contract is "
                  "wrong"}, 3, "goal contract is wrong"),
                (None, 3, "no usable verdict")):
            loop.EVENTS.unlink(missing_ok=True)
            gens, _, _ = self.cap(dict(verdict, evidence=[]) if verdict
                                  else None)
            self.assertEqual(len(gens), n_gens, verdict)
            esc = [e for e in self.events() if e["event"] == "escalate"]
            self.assertIn(said, esc[0]["detail"])

    def test_a_replan_from_the_cap_adjudicator_is_gated(self):
        _, _, st = self.cap({"verdict": "REPLAN", "evidence": [],
                             "reason": "ticket 1 is under-specified"},
                            pass_on=4)
        self.assertEqual(st["replans"], 1)
        self.assertIn("replan", [e["event"] for e in self.events()])
        self.assertEqual(st["phase"], "final_eval")


class TestOutputGate(IterateCase):
    """Before any audit: every Output exists, a Run Command left a log, a
    Test Contract left its red log, no owned criterion reads red."""

    PLAN_TEXT = OUTPUT_PLAN

    def drive(self, gen):
        calls = self.script([cap_or(self.PASS)],
                            generator=lambda n: gen(n) and None)
        return calls, self.iterate()

    def ran(self):
        (self.tmp / "logs" / "latest.log").write_text("ran")
        return True

    def complete(self, n=0):
        (self.tmp / "src").mkdir(exist_ok=True)
        (self.tmp / "src" / "writer.py").write_text("print(1)")
        self.results({"metrics": {"acc": 0.5}})
        return self.ran()

    def gates(self):
        return [e for e in self.events() if e["event"] == "output_gate"]

    def test_output_paths_come_from_prose(self):
        self.assertEqual(loop.output_paths(OUTPUT_PLAN),
                         ["src/writer.py", "results/out.json"])

    def test_a_missing_output_is_a_retry_and_buys_no_audit(self):
        calls, _ = self.drive(lambda n: self.ran())
        self.assertIn("src/writer.py", self.gates()[0]["detail"])
        self.assertEqual(self.audits(calls), [])
        self.assertEqual(self.ledger()[0]["verdict"], "RETRY")
        self.assertIn("src/writer.py", self.ledger()[0]["reason"])

    def test_a_run_command_that_left_no_log_is_a_retry(self):
        def gen(n):
            (self.tmp / "src").mkdir(exist_ok=True)
            (self.tmp / "src" / "writer.py").write_text("x")
        self.drive(gen)
        self.assertIn("no log", self.gates()[0]["detail"])

    def test_an_owned_criterion_reading_red_blocks_pass(self):
        def gen(n):
            self.complete()
            self.results({"metrics": {"acc": 0.0}})
        _, st = self.drive(gen)
        self.assertIn("owned criterion", self.gates()[0]["detail"])
        self.assertNotEqual(st.get("phase"), "final_eval")

    def test_the_retry_carries_what_is_missing_then_passes(self):
        calls, st = self.drive(lambda n: self.complete() if n == 2
                               else self.ran())
        self.assertIn("src/writer.py", self.gen_prompts(calls)[1])
        self.assertEqual(st["phase"], "final_eval")

    def test_an_abandoned_run_is_retried_unchanged_not_a_no_op(self):
        calls, _ = self.drive(lambda n: None)      # writes nothing, 3x
        self.assertEqual(len(self.gen_prompts(calls)), 3)
        self.assertNotIn("no_op_session", self.kinds())
        self.assertTrue([e for e in self.events()
                         if e["event"] == "stop_adjudicated"
                         and "retry cap" in e["detail"]])

    def test_a_test_contract_needs_its_red_run_on_disk(self):
        (self.tmp / "Plan.md").write_text(TDD_PLAN)
        calls, _ = self.drive(self.complete)
        self.assertIn("red run", self.gates()[0]["detail"])
        self.assertIn("tdd-red-1.log", self.gates()[0]["detail"])
        self.assertIn("Red log: logs/tdd-red-1.log",
                      self.gen_prompts(calls)[0])
        loop.EVENTS.unlink()
        loop.LEDGER.unlink()

        def red_first(n):
            (self.tmp / "logs" / "tdd-red-1.log").write_text(
                "FAILED test_writes - ModuleNotFoundError")
            return self.complete()
        self.drive(red_first)
        self.assertEqual(self.gates(), [])
        self.assertEqual(self.ledger()[0]["verdict"], "PASS")

    def test_no_test_contract_in_any_wording_needs_no_red_log(self):
        _, st = self.drive(self.complete)              # OUTPUT_PLAN: none
        self.assertEqual(self.gates(), [])
        for tc in ("none", " N/A", "-", "none -- no new code, nothing to TDD.",
                   "\n- No application logic is introduced by this ticket "
                   "(scaffolding\n  only) -- no Test Contract.", "None."):
            self.assertTrue(loop.NO_CONTRACT.match(tc), tc)
        for tc in ("\n- test_writes: input -> writes results/out.json",
                   "\n- No-arg call -> raises TypeError",
                   "\n- none_given: x → y",
                   "\n- `test_basic`: count_words('a') → {'a': 1}"):
            self.assertFalse(loop.NO_CONTRACT.match(tc), tc)
        body = ("### Phase 1, Step 1: Setup\n**Output:** x\n"
                "**Test Contract:** none -- no new code, nothing to TDD.\n"
                "**Boundary:** x\n**Run Command:** true 2>&1 | tee "
                "logs/latest.log\n")
        gaps = loop.output_gaps(body, "Phase 1, Step 1", 1, 0, [], [])
        self.assertFalse(any("red run" in g for g in gaps), gaps)

    def test_a_resumed_ticket_is_judged_on_its_first_red_log(self):
        (self.tmp / "Plan.md").write_text(TDD_PLAN)
        (self.tmp / "logs" / "tdd-red-1.log").write_text("FAILED test_writes")
        calls = self.script([self.PASS],
                            generator=lambda n: self.complete() and None)
        st = self.iterate(self.iterate_state(
            iteration=1, red_iter={"Phase 1, Step 1": 1}))
        self.assertEqual(st["iteration"], 2)
        self.assertEqual(self.gates(), [])
        self.assertEqual(self.ledger()[0]["verdict"], "PASS")
        self.assertIn("Red log: logs/tdd-red-1.log",
                      self.gen_prompts(calls)[0])

    def test_the_red_log_number_is_fixed_until_a_gate_clears(self):
        st = self.iterate_state(iteration=3)
        self.assertEqual(loop.red_log_n(st, "Phase 1, Step 1"), 3)
        st["iteration"] = 4
        self.assertEqual(loop.red_log_n(st, "Phase 1, Step 1"), 3)
        self.assertEqual(loop.load(loop.STATE, {})["red_iter"],
                         {"Phase 1, Step 1": 3})
        loop.flush_pregate = lambda what: ""
        loop.gate_cleared(self.write_goal(), st, "replan #1 approved")
        self.assertEqual(st["red_iter"], {})       # a replan reuses IDs


class TestStopAdjudication(IterateCase):
    """A Generator stop, or a live Evaluator that wrote no verdict, is
    adjudicated or asked again -- never read as a verdict."""

    def stops_once(self, report):
        return lambda n: report if n == 1 else None

    def test_an_adjudicated_replan_takes_the_replan_route(self):
        loop.flush_pregate = lambda what: "deadbee"
        self.script([lambda p: {"verdict": "REPLAN", "reason": "the plan "
                                "reads a shape that is not there",
                                "evidence": ["Goal.md:15"]}
                     if "Mode 3" in p else
                     {"verdict": "OK"} if "Mode 1" in p else self.PASS],
                    generator=self.stops_once(
                        "STATUS: stopped — spec contradicts Goal.md"))
        st = self.iterate()
        self.assertEqual(st["replans"], 1)
        self.assertEqual(st["phase"], "final_eval")
        self.assertIn("replan", self.kinds())
        self.assertTrue(any(e["event"] == "stop_adjudicated"
                            and "REPLAN" in e["detail"]
                            for e in self.events()))
        rows = [r for r in self.ledger() if r.get("stopped")]
        self.assertEqual([r["verdict"] for r in rows], ["REPLAN"])

    def test_an_adjudicated_retry_carries_what_was_missed(self):
        calls = self.script(
            [lambda p: {"verdict": "RETRY", "reason": "step 2's input is "
                        "written by step 1; re-read the Depends On field"}
             if "Mode 3" in p else self.PASS],
            generator=self.stops_once("STATUS: stopped — circular spec"))
        st = self.iterate()
        self.assertEqual(st["replans"], 0)
        self.assertIn("re-read the Depends On field",
                      self.gen_prompts(calls)[1])
        self.assertEqual(st["phase"], "final_eval")

    def test_an_adjudicated_or_unusable_escalate_reaches_the_user(self):
        for verdict, said in (
                ({"verdict": "ESCALATE", "reason": "the defect implicates "
                  "the goal contract"}, "goal contract"),
                (None, "needs an architectural decision")):
            loop.EVENTS.unlink(missing_ok=True)
            self.script([verdict], generator=lambda n: (
                "STATUS: stopped — needs an architectural decision"))
            st = self.iterate()
            esc = [e for e in self.events() if e["event"] == "escalate"]
            self.assertIn(said, esc[0]["detail"])
            self.assertEqual(st["replans"], 0)
            self.assertNotIn("[x]", (self.tmp / "Plan.md").read_text())

    def test_the_reports_own_status_line_says_whether_it_stopped(self):
        """preview.15 (retro-20261217 7.5): a pass whose notes quoted the
        last attempt's stop was read as a stop, twice in one experiment."""
        for rep, want in (
                ("STATUS: stopped — spec gap", True),
                ("**STATUS:** stopped\nwhy", True),
                ("- STATUS: `stopped`", True),
                ("needs a decision. STATUS: stopped", True),   # no line
                ("STATUS: pass\n- attempt 1 said `STATUS: stopped`", False),
                ("The last report read STATUS: stopped.\nSTATUS: pass",
                 False),
                ("STATUS: fail", False), ("done", False)):
            self.assertEqual(loop.reported_stop(rep), want, rep)
        calls = self.script([self.PASS], generator=lambda n:
                            "STATUS: pass\nattempt 1 was `STATUS: stopped`")
        self.iterate()
        self.assertFalse([p for r, p in calls if "Mode 3" in p])

    def test_a_stop_report_leaves_no_open_handle(self):
        import gc
        import warnings
        self.script([{"verdict": "ESCALATE", "reason": "spec gap",
                      "evidence": ["x"]}],
                    generator=lambda n: "STATUS: stopped\nthe Spec "
                                        "contradicts itself")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            self.iterate()
            gc.collect()
        self.assertEqual([str(w.message) for w in caught
                          if issubclass(w.category, ResourceWarning)], [])

    def test_a_live_evaluator_without_a_verdict_is_asked_once_more(self):
        calls = []

        def forgets_once(st, role, prompt, *a, **k):
            calls.append(prompt)
            st["session_died"] = False
            if len(calls) == 2:
                loop.VERDICT.write_text(json.dumps(self.PASS))
            return "forgot"
        loop.claude = forgets_once
        loop.evaluator_verdict({}, "Mode 2 -- evaluation")
        self.assertEqual(len(calls), 2)
        self.assertIn("WITHOUT writing verdict.json", calls[1])
        self.assertIn("verdict_missing", self.kinds())
        # a verdict on the first try, or a dead session, is not re-asked
        for died, writes in ((False, True), (True, False)):
            loop.VERDICT.unlink(missing_ok=True)
            loop.EVENTS.unlink(missing_ok=True)
            calls = []

            def once(st, role, prompt, *a, d=died, w=writes, **k):
                calls.append(role)
                st["session_died"] = d
                if w:
                    loop.VERDICT.write_text('{"verdict": "OK"}')
                return ""
            loop.claude = once
            loop.evaluator_verdict({}, "Mode 1 -- contract review")
            self.assertEqual(calls, ["evaluator"])
            self.assertNotIn("verdict_missing", self.kinds())


class TestDeadSessions(DriverCase):
    """A session that died is re-dispatched once; a connectivity death
    waits for the network off the runtime clock; neither is an attempt
    or a verdict."""

    def stub_runs(self, outcomes):
        """Each outcome: 'dead' (no output, exit 1), 'net' (a
        connectivity error), 'junk' (unparseable) or 'ok'; consumed in
        order, the last repeats."""
        real, seen = loop.subprocess, []

        def run(cmd, **k):
            o = outcomes[min(len(seen), len(outcomes) - 1)]
            seen.append(o)
            out = {"dead": "", "junk": "not json",
                   "net": json.dumps({
                       "is_error": True, "subtype": "error_api",
                       "result": "API Error: getaddrinfo EAI_AGAIN "
                                 "api.anthropic.com", "total_cost_usd": 0}),
                   "ok": json.dumps({"total_cost_usd": 2.0,
                                     "result": "done"})}[o]
            return types.SimpleNamespace(
                stdout=out, returncode=1 if o in ("dead", "junk") else 0,
                stderr="API Error 529 Overloaded" if o == "dead" else "")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(setattr, loop, "subprocess", real)
        return seen

    def died(self):
        return [e for e in self.events() if e["event"] == "session_died"]

    def test_a_dead_session_is_redispatched_once(self):
        self.write_goal()
        for outcomes, calls, dead, deaths in ((["dead", "ok"], 2, False, 1),
                                              (["dead"], 2, True, 2),
                                              (["ok"], 1, False, 0)):
            loop.EVENTS.unlink(missing_ok=True)
            seen = self.stub_runs(outcomes)
            st = {"spent_usd": 0.0}
            loop.claude(st, "evaluator", "p")
            self.assertEqual(len(seen), calls, outcomes)
            self.assertEqual(st["session_died"], dead)
            self.assertEqual(len(self.died()), deaths)
        st = {"spent_usd": 0.0}
        self.stub_runs(["dead", "ok"])
        loop.EVENTS.unlink()
        self.assertEqual(loop.claude(st, "evaluator", "p"), "done")
        self.assertEqual(st["spent_usd"], 2.0)              # billed once
        self.assertIn("529", self.died()[0]["detail"])

    def test_unparseable_output_costs_nothing_and_does_not_wait(self):
        self.write_goal()
        self.stub_runs(["junk"])
        loop.network_up = lambda: (_ for _ in ()).throw(
            AssertionError("probed the network for a non-network death"))
        st = {"spent_usd": 1.0}
        loop.claude(st, "evaluator", "p")
        self.assertTrue(st["session_died"])
        self.assertEqual(st["spent_usd"], 1.0)
        self.assertNotIn("network_wait", [e["event"] for e in self.events()])

    def network(self):
        self.clock = FakeClock(start=1_000_000.0, step=60.0)
        loop.time = self.clock
        self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                 "max_network_wait_min": 3})

    def test_an_outage_that_ends_is_waited_out_off_the_clock(self):
        self.network()
        seen = self.stub_runs(["net", "net", "ok"])
        probes = iter([False, False, True])
        loop.network_up = lambda: next(probes, True)
        st = {"run_epoch": self.clock.time(), "run_hours": 0.0}
        self.assertEqual(loop.claude(st, "generator", "p"), "done")
        self.assertFalse(st["session_died"])
        self.assertEqual(seen, ["net", "net", "ok"])
        kinds = [e["event"] for e in self.events()]
        self.assertIn("network_wait", kinds)
        self.assertIn("network_restored", kinds)
        self.assertNotIn("network_wait_exhausted", kinds)
        self.assertTrue(st.get("run_epoch"), "the clock restarted")
        # 3 probe sleeps of 60 s happened; none of them is runtime
        self.assertLess(loop.wall_hours(st), 3 * 60 / 3600)

    def test_an_outage_that_outlasts_the_cap_is_a_dead_session(self):
        self.network()
        seen = self.stub_runs(["net"])
        loop.network_up = lambda: False
        st = {}
        loop.claude(st, "generator", "p")
        self.assertTrue(st["session_died"])
        self.assertIn("not restored within 3 min", st["session_died_why"])
        self.assertIn("network_wait_exhausted",
                      [e["event"] for e in self.events()])
        self.assertEqual(seen.count("net"), 2, "no re-dispatch storm")

    def test_in_the_loop_a_death_is_named_and_is_not_an_attempt(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.git_commit = lambda msg: "deadbee"
        self.results({"metrics": {"acc": 0.5}})

        def dead_evaluator(st, role, *a, **k):
            st["session_died"] = role == "evaluator"
            return ""
        loop.claude = dead_evaluator
        loop.phase_iterate(self.write_goal(), self.iterate_state())
        self.assertIn("escalate", [e["event"] for e in self.events()])
        reason = self.ledger()[-1]["reason"]
        self.assertIn("died", reason)          # not a protocol failure
        self.assertNotIn("missing verdict.json", reason)
        loop.EVENTS.unlink()
        loop.LEDGER.unlink()

        def dead(st, role, *a, **k):
            st["session_died"] = True
            st["session_died_why"] = "connectivity not restored"
            return ""
        loop.claude = dead
        loop.phase_iterate(self.write_goal(), self.iterate_state())
        rows = self.ledger()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("session_died"))
        self.assertEqual(rows[0]["attempt"], 0, "not an attempt")
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("output_gate", kinds)
        self.assertNotIn("retry", kinds)
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("infrastructure", esc[0]["detail"])


class TestAudits(IterateCase):
    """Which ticket buys an audit: a first green always; `milestone`,
    `Audit:`, a no-code Trial re-run; the audit tier; and an audit
    leaves no trace."""

    def drive(self, plan, cadence, green=True, **goal):
        (self.tmp / "Plan.md").write_text(plan)
        calls = self.script()
        st = self.iterate(self.iterate_state(
            criteria_green=["acc@results/out.json"] if green else []),
            evaluation_cadence=cadence, **goal)
        return calls, st

    def test_a_first_green_buys_an_audit_under_any_cadence(self):
        self.results({"metrics": {"acc": 0.0}})
        calls = self.script(generator=lambda n: self.results(
            {"metrics": {"acc": 0.5}}))
        self.iterate(evaluation_cadence="final-pass")
        self.assertIn("first_green", self.kinds())
        a = [p for r, p in calls if r == "evaluator"][0]
        self.assertIn("FIRST", a)
        self.assertIn("acc", a)
        deferred = PLAN.replace("**Boundary:** src/\n",
                                "**Boundary:** src/\n**Audit:** deferred\n", 1)
        calls, _ = self.drive(deferred, "per-iteration", green=False)
        self.assertIn("FIRST time", self.audits(calls)[0])

    def test_an_unchanged_green_waits_for_the_last_ticket(self):
        calls, _ = self.drive(PLAN, "final-pass")
        self.assertEqual([r for r, _ in calls],
                         ["generator", "generator", "evaluator"])
        self.assertIn("deferred", str(self.ledger()[0]["reason"]))
        self.assertNotIn("first_green", self.kinds())

    def test_audit_deferred_and_per_iteration(self):
        calls, _ = self.drive(PLAN, "per-iteration")
        self.assertEqual(len(self.audits(calls)), 2)
        loop.LEDGER.unlink()
        calls, _ = self.drive(PLAN.replace(
            "**Boundary:** src/\n", "**Boundary:** src/\n**Audit:** "
            "deferred\n", 1), "per-iteration")
        a = self.audits(calls)
        self.assertEqual(len(a), 1)                # the last is always
        self.assertIn("Phase 1, Step 2", a[0])
        self.assertIn("Audit: deferred", self.ledger()[0]["reason"])

    def test_milestone_audits_cover_the_tickets_before_them(self):
        calls, st = self.drive(PLAN, "milestone")
        a = self.audits(calls)
        self.assertEqual(len(a), 1)
        self.assertIn("Phase 1, Step 2", a[0])
        self.assertIn("without their own audit: Phase 1, Step 1", a[0])
        self.assertEqual(st.get("unaudited"), [])
        self.assertIn("deferred", self.ledger()[0]["reason"])
        calls, _ = self.drive(PLAN.replace(
            "**Boundary:** src/\n", "**Boundary:** src/\n**Audit:** "
            "required\n", 1), "milestone")
        self.assertEqual(len(self.audits(calls)), 2)
        cfg = self.write_goal()
        todo = [("A", "a", "### A\n**Boundary:** src/\n"),
                ("B", "b", "### B\n**Trial:** python3 run.py\n")]
        self.assertTrue(loop.milestone_ticket(cfg, "", todo, "A", todo[0][2]))
        todo[1] = ("B", "b", "### B\n**Boundary:** src/\n")
        self.assertFalse(loop.milestone_ticket(cfg, "", todo, "A",
                                               todo[0][2]))

    def test_a_no_code_trial_rerun_is_deferred(self):
        for n in ("run_trial", "tree_fingerprint"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
        loop.run_trial = lambda *a, **k: True
        trials = THREE
        for b in ("src/", "src/other/", "src/third/"):
            trials = trials.replace(f"**Boundary:** {b}\n",
                                    f"**Boundary:** {b}\n**Trial:** true\n")
        for fingerprint, n_audits in ((lambda: "same", 2),
                                      (iter("abcdefghij").__next__, 3)):
            loop.LEDGER.unlink(missing_ok=True)
            loop.tree_fingerprint = fingerprint
            calls, _ = self.drive(trials, "per-iteration", green=False,
                                  type="experiment")
            a = self.audits(calls)
            self.assertEqual(len(a), n_audits)
        # first green audited; a no-code re-run free; the last never
        loop.LEDGER.unlink()
        loop.tree_fingerprint = lambda: "same"
        calls, _ = self.drive(trials, "per-iteration", green=False,
                              type="experiment")
        a = self.audits(calls)
        self.assertIn("'Phase 1, Step 1'", a[0])
        self.assertIn("'Phase 1, Step 3'", a[1])
        self.assertIn("no code change", self.ledger()[1]["reason"])

    def test_only_the_routine_audit_uses_the_audit_tier(self):
        cfg = {"models": dict(loop.DEFAULT_MODELS)}
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator", "claude-opus-5-5", "high"))
        cfg["models"]["evaluator_audit"] = "claude-sonnet-5-5"
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator_audit", "claude-sonnet-5-5", "high"))
        cfg["effort"] = {"evaluator_audit": "medium"}
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit")[2],
                         "medium")
        self.assertEqual(loop.session_choice(cfg, "evaluator")[0],
                         "evaluator")
        loop.validate_goal(dict(VALID_GOAL, models=dict(
            VALID_GOAL["models"], evaluator_audit="claude-sonnet-5"),
            effort={"evaluator_audit": "medium"}))
        self.dies(loop.validate_goal, dict(VALID_GOAL, models=dict(
            VALID_GOAL["models"], evaluator_audit="sonnet")))
        (self.tmp / "Plan.md").write_text(THREE)
        self.results({"metrics": {"acc": 0.0}})
        seen = []

        def fake(_st, role, prompt, *a, **k):
            if role == "generator":
                self.results({"metrics": {"acc": 0.5}})
            if role == "evaluator":
                seen.append(k.get("tier", ""))
                loop.VERDICT.write_text(json.dumps(self.PASS))
            return "done"
        loop.claude = fake
        goal = self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                           evaluator_audit="claude-sonnet-5-5"))
        st = self.iterate_state()
        loop.phase_iterate(goal, st)
        loop.phase_final(goal, st)
        # first green: full; 2 and 3: the tier; final: full
        self.assertEqual(seen, ["", "audit", "audit", ""])
        st = {"roles": {"evaluator_audit": {"sessions": 3, "minutes": 12.0,
                                             "usd": 1.5}}}
        text = "\n".join(loop.role_table(goal, st, live=False))
        self.assertIn("evaluator_audit ", text)
        self.assertIn("claude-sonnet-5-5", text)


class TestAuditLeavesNoTrace(DriverCase):
    """restore_tree(): whatever an audit changed besides Evaluation.md
    and verdict.json is put back, uncommitted work included."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")
        (self.tmp / ".gitignore").write_text("logs/\n")
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "counter.py").write_text("raise TypeError\n")
        (self.tmp / "src" / "gone.py").write_text("x = 1\n")
        (self.tmp / "run.sh").write_text("#!/bin/sh\n")
        (self.tmp / "run.sh").chmod(0o755)
        loop.sh("git add -A && git commit -q -m base")
        # the Generator's uncommitted work is part of what is restored
        (self.tmp / "src" / "new.py").write_text("def f(): pass\n")

    def test_what_the_audit_changed_is_put_back(self):
        before = loop.tree_snapshot()
        self.assertTrue(before)
        self.assertIn("?? src/new.py",                 # the real index
                      loop.sh("git status --porcelain").stdout)
        (self.tmp / "Evaluation.md").write_text("# audit\n")
        self.assertEqual(loop.restore_tree(before, "evaluator"), [])
        self.assertNotIn("audit_restored", [e["event"] for e in self.events()])
        (self.tmp / "src" / "counter.py").write_text("pass  # injected\n")
        (self.tmp / "src" / "new.py").write_text("broken\n")
        (self.tmp / "src" / "gone.py").unlink()
        (self.tmp / "run.sh").write_text("#!/bin/sh\nexit 1\n")
        (self.tmp / "src" / "stray.py").write_text("tmp\n")
        (self.tmp / "logs" / "audit.log").write_text("ran\n")
        got = loop.restore_tree(before, "evaluator")
        self.assertEqual(sorted(got), ["run.sh", "src/counter.py",
                                       "src/gone.py", "src/new.py",
                                       "src/stray.py"])
        self.assertEqual((self.tmp / "src/counter.py").read_text(),
                         "raise TypeError\n")
        self.assertEqual((self.tmp / "src/new.py").read_text(),
                         "def f(): pass\n")
        self.assertTrue((self.tmp / "src/gone.py").exists())
        self.assertFalse((self.tmp / "src/stray.py").exists())
        self.assertTrue(os.access(self.tmp / "run.sh", os.X_OK))
        self.assertTrue((self.tmp / "Evaluation.md").exists())
        self.assertTrue((self.tmp / "logs/audit.log").exists())
        ev = [e for e in self.events() if e["event"] == "audit_restored"]
        self.assertEqual(len(ev), 1)
        self.assertIn("src/counter.py", ev[0]["detail"])

    def test_the_drivers_own_files_are_not_restored(self):
        before = loop.tree_snapshot()            # events.jsonl not ignored
        loop.event("session_done", detail="review round")
        (self.tmp / "journal" / "traces").mkdir(parents=True)
        (self.tmp / "journal" / "traces" / "s.jsonl").write_text("{}\n")
        (self.tmp / "goal-review.json").write_text("{}")
        self.assertEqual(loop.restore_tree(before, "evaluator"), [])
        self.assertIn("session_done", [e["event"] for e in self.events()])
        self.assertTrue((self.tmp / "journal/traces/s.jsonl").exists())
        self.assertTrue((self.tmp / "goal-review.json").exists())

    def test_every_evaluator_dispatch_is_guarded(self):
        def fake(st, role, prompt, **k):
            (self.tmp / "src" / "counter.py").write_text("pass\n")
            (self.tmp / "verdict.json").write_text('{"verdict": "PASS"}')
            return ""
        loop.claude = fake
        loop.evaluator_verdict({}, "audit")
        self.assertEqual((self.tmp / "src/counter.py").read_text(),
                         "raise TypeError\n")
        self.assertTrue(loop.VERDICT.exists())
        shutil.rmtree(self.tmp / ".git")                   # no git, no guard
        self.assertEqual(loop.tree_snapshot(), "")
        self.assertEqual(loop.restore_tree("", "evaluator"), [])


class TestCarry(IterateCase):
    """`carry` lines reach later dispatches until `resolved`; `backlog`
    lines and unresolved carry become Open entries."""

    PLAN_TEXT = THREE

    def test_a_carry_line_reaches_later_generators_and_the_final_audit(self):
        calls = self.script([lambda p: dict(self.PASS, carry=[
            "reference forward keeps gradients; peak memory will show it"])
            if "'Phase 1, Step 1'" in p else self.PASS])
        cfg = self.write_goal()
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        loop.phase_final(cfg, st)
        gens = self.gen_prompts(calls)
        self.assertNotIn("Carried findings", gens[0])
        self.assertIn("keeps gradients", gens[1])
        self.assertIn("keeps gradients", gens[2])
        final = [p for r, p in calls if "FINAL evaluation" in p]
        self.assertIn("keeps gradients", final[0])
        self.assertIn("resolved / does not apply", final[0])
        self.assertEqual(st["carry"][0]["from"], "Phase 1, Step 1")
        self.assertIn("carry", self.kinds())

    def test_ids_resolution_and_repeats(self):
        st = {}
        loop.absorb_carry(st, {"carry": ["a", "Test X has no negative case"]},
                          "t1")
        self.assertEqual([i["id"] for i in st["carry"]], ["c1", "c2"])
        text = loop.carry_text(st, audit=True)
        self.assertIn("[c1] [t1] a", text)
        self.assertIn("`resolved`", text)
        loop.absorb_carry(st, {"resolved": ["c1"], "carry": [
            "test x  has no negative case", "new one"]}, "t2")
        self.assertEqual([i["line"] for i in st["carry"]],
                         ["Test X has no negative case", "new one"])
        ev = [e for e in self.events() if e["event"] == "carry_resolved"]
        self.assertIn("[c1] a", ev[0]["detail"])
        self.assertIn("1 repeat(s)", self.events()[-1]["detail"])
        st = {"carry": [{"from": "t0", "line": "old"}]}   # before ids
        loop.absorb_carry(st, {"resolved": ["c1"]}, "t1")
        self.assertEqual(st["carry"], [])
        loop.absorb_carry(st, {"carry": []}, "none")
        loop.absorb_carry(st, {}, "none")
        self.assertEqual(loop.carry_text({}), "")

    def test_the_list_is_bounded_and_evicts_to_the_backlog(self):
        st = {"carry": [{"from": "t", "line": f"old {i}"}
                        for i in range(loop.CARRY_MAX - 1)]}
        loop.absorb_carry(st, {"carry": ["new a"]}, "audit")       # fits
        self.assertEqual([e for e in self.events()
                          if e["event"] == "carry_evicted"], [])
        loop.absorb_carry(st, {"carry": ["new b", "new c"]}, "audit")
        self.assertEqual(len(st["carry"]), loop.CARRY_MAX)
        self.assertEqual(st["carry"][-1]["line"], "new c")
        ev = [e for e in self.events() if e["event"] == "carry_evicted"]
        self.assertEqual(len(ev), 1)
        self.assertIn("old 0", ev[0]["detail"])
        self.assertIn("old 1", ev[0]["detail"])
        self.assertNotIn("old 2", ev[0]["detail"])
        self.assertEqual([b["line"] for b in st["backlog"]],
                         ["old 0", "old 1"])

    def test_backlog_lines(self):
        st = {}
        loop.absorb_carry(st, {"backlog": ["tests/test_config.py:24 is "
                                           "vacuous; no Boundary left"],
                               "carry": ["Backlog: the default -n is never "
                                         "tested", "keep x",
                                         "cli.py leaks a handle"]}, "t1")
        self.assertEqual([i["line"] for i in st["carry"]],
                         ["keep x", "cli.py leaks a handle"])
        self.assertEqual([b["line"] for b in st["backlog"]],
                         ["tests/test_config.py:24 is vacuous; no Boundary "
                          "left", "the default -n is never tested"])
        self.assertIn("backlog", self.kinds())
        self.assertNotIn("vacuous", loop.carry_text(st))
        # a line opening with a carried id moves it; one inside does not
        loop.absorb_carry(st, {"backlog": [
            "c2 [t1]: cli.py leaks a handle; no Boundary left",
            "see c1 for context: x"]}, "t2")
        self.assertEqual([i["id"] for i in st["carry"]], ["c1"])
        self.assertIn("carry_resolved", self.kinds())
        audit = loop.carry_text(st, audit=True)
        self.assertNotIn("cli.py", audit.split("Already in the backlog")[0])
        self.assertIn("Already in the backlog", audit)
        self.assertIn("`c3: ...`", audit)
        self.assertNotIn("Already in the backlog", loop.carry_text(st))
        # unlabelled backlog is debt (preview.7): only the carry is left
        self.assertEqual(loop.open_findings(st),
                         [("open", "keep x (t1; carried, never resolved)")])

    def test_backlog_kinds_decide_where_a_finding_goes(self):
        """D1 (twaiOcrV2 retro): Open grew 8 -> 45, 24 of them code debt;
        eleven planted breaks the suite missed were filed as backlog."""
        st = {}
        loop.absorb_carry(st, {"carry": ["guidance"], "backlog": [
            "defect: planting acc := 0 in metrics() leaves the suite green",
            "fact: the wrapper refuses dirs inside the repo",
            "question: does the rule transfer to scans?",
            "debt: _parse_errors reads the latest raw run",
            "an unlabelled style note"]}, "t1")
        loop.absorb_carry(st, {"backlog": [
            "c1: fact: guidance turned out to be a fact"]}, "t1")
        self.assertEqual([i["line"] for i in st["carry"]],
                         ["defect: planting acc := 0 in metrics() leaves "
                          "the suite green"])                # carried
        got = loop.open_findings(st)
        self.assertIn(("known", "the wrapper refuses dirs inside the repo "
                                "(t1)"), got)
        self.assertIn(("known", "guidance turned out to be a fact (t1)"), got)
        self.assertIn(("open", "does the rule transfer to scans? (t1)"), got)
        self.assertFalse([x for x in got if "_parse_errors" in x[1]
                          or "style note" in x[1]])        # the record's
        self.assertEqual(len(got), 4)
        # preview.8: a carried defect reaches Open without its label
        self.assertIn(("open", "planting acc := 0 in metrics() leaves the "
                               "suite green (t1; carried, never resolved)"),
                      got)

    def test_the_final_audit_resolves_and_leaves_a_backlog(self):
        st = self.iterate_state(phase="final_eval")
        loop.absorb_carry(st, {"carry": ["a", "b"]}, "t1")
        self.script([dict(self.PASS, resolved=["c1"],
                          backlog=["question: for a later loop"])])
        loop.phase_final(self.write_goal(), st)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(loop.open_findings(st),
                         [("open", "for a later loop (final audit)"),
                          ("open", "b (t1; carried, never resolved)")])


class TestPauseAfter(IterateCase):
    """`loop.py pause-after <ticket>`: stop after that ticket passes."""

    def test_the_command_records_the_flag_and_validates_the_ticket(self):
        loop.STATE.write_text(json.dumps({"phase": "iterate"}))
        out = self.run_cmd("pause-after", "Phase 1, Step 1")
        self.assertIn("will pause after Phase 1, Step 1", out)
        self.assertEqual(loop.pause_requested(), "Phase 1, Step 1")
        self.assertNotIn("pause_after", json.loads(loop.STATE.read_text()))
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.run_cmd("pause-after", "Phase 9, Step 9")

    def test_the_driver_pauses_after_that_ticket_even_across_saves(self):
        loop.STATE.write_text(json.dumps({"phase": "gate"}))
        self.run_cmd("pause-after", "Phase 1, Step 1")
        st = self.iterate_state()
        loop.save(loop.STATE, st)        # the driver's own copy, no key
        calls = self.script(says="STATUS: pass")
        self.iterate(st, evaluation_cadence="final-pass")
        self.assertIn("paused", self.kinds())
        self.assertEqual(st["phase"], "iterate", "resumable")
        self.assertEqual(loop.pause_requested(), "", "consumed on firing")
        self.assertEqual([r for r, _ in calls].count("generator"), 1)
        todo = [i for i, *_r, d in loop.tickets(
            (self.tmp / "Plan.md").read_text()) if not d]
        self.assertEqual(todo, ["Phase 1, Step 2"])

    def test_without_the_flag_the_loop_runs_on(self):
        calls = self.script(says="STATUS: pass")
        self.iterate(evaluation_cadence="final-pass")
        self.assertEqual([r for r, _ in calls].count("generator"), 2)
        self.assertNotIn("paused", self.kinds())


class TestStateFile(IterateCase):
    """loop-state.json: atomic, refused when corrupt, and it carries the
    attempt and spend across a restart."""

    def test_save_is_atomic(self):
        good = {"phase": "iterate", "iteration": 7, "spent_usd": 41.5}
        loop.save(loop.STATE, good)
        real = Path.write_text

        def dies_half_way(self_, data, *a, **k):
            real(self_, data[:len(data) // 2], *a, **k)
            raise OSError("disk full")
        Path.write_text = dies_half_way
        try:
            with self.assertRaises(OSError):
                loop.save(loop.STATE, dict(good, iteration=8))
        finally:
            Path.write_text = real
        self.assertEqual(loop.load(loop.STATE, None), good)

    def test_absent_is_fresh_and_corrupt_refuses_to_start(self):
        st = loop.load_state()
        self.assertEqual((st["phase"], st["iteration"]), ("plan", 0))
        loop.STATE.write_text('{"phase": "iterate", "iterat')
        self.assertIn("loop-state.json", self.dies(loop.load_state))

    def test_spend_survives_the_phase_boundary(self):
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 10.0, "result": "ok"})),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(setattr, loop, "subprocess", real)
        cfg = self.write_goal(budgets={"max_usd": 25, "max_iterations": 99})
        st = {"spent_usd": 0.0, "iteration": 0, "replans": 0,
              "started_epoch": loop.time.time()}
        for _ in range(2):
            loop.claude(st, "planner", "p")
            loop.save(loop.STATE, st)       # what every phase does
        self.assertEqual(st["spent_usd"], 20.0)
        self.assertEqual(loop.load(loop.STATE, {})["spent_usd"], 20.0)
        self.assertEqual(loop.budget_exceeded(st, cfg), "")
        loop.claude(st, "planner", "p")
        self.assertEqual(loop.budget_exceeded(st, cfg), "max_usd")

    def test_the_attempt_count_survives_a_restart(self):
        class DriverDied(BaseException):
            pass

        died = []

        def gen(n):
            if n == 2 and not died:
                died.append(1)
                raise DriverDied                       # mid-attempt 2
        calls = self.script([{"verdict": "RETRY", "evidence": [
            "pytest: 1 failed"], "reason": "the writer rounds twice"},
            self.PASS], generator=gen)
        with self.assertRaises(DriverDied):
            self.iterate()
        del calls[:]
        loop.phase_iterate(self.write_goal(), loop.load(loop.STATE, None))
        p = self.gen_prompts(calls)[0]
        self.assertIn("This is attempt 2", p)
        self.assertIn("the writer rounds twice", p)
        self.assertEqual([r["attempt"] for r in self.ledger()
                          if r["ticket"] == "Phase 1, Step 1"], [1, 2])
