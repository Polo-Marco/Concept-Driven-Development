"""[pair]: the user and one session change the tree together
(8.4.0-preview.10). The driver opens and closes the session; the hook
holds it; one audit reads what it committed."""
import json
import os
import shutil
import signal

from harness import DriverCase, hook_verdict, loop, md_contract

DESIGN = """# Design

| Component | Now | Why | Status |
|---|---|---|---|
| output | plain text and JSON | the owner, in a pair session | decided |
"""


class PairCase(DriverCase):

    def setUp(self):
        super().setUp()
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "a.py").write_text("x = 1\n")
        (self.tmp / ".gitignore").write_text("logs/\n")
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t && git add -A && "
                "git commit -qm base")

    def commit(self, text="x = 2\n", msg="pair: change a"):
        (self.tmp / "src" / "a.py").write_text(text)
        loop.sh(f"git add -A && git commit -qm '{msg}'")

    def reap(self):
        ps = loop.load(self.tmp / "pair-state.json", {}) or {}
        for r in ps.get("runs") or []:
            for key, kill in (("sup", os.kill), ("pgid", os.killpg)):
                try:
                    kill(int(r[key]), signal.SIGKILL)
                except (OSError, KeyError, TypeError, ValueError):
                    pass

    def audit(self, verdict):
        """Stub the audit session; returns the prompts it was given."""
        seen = []

        def fake(_st, role, prompt, *a, **k):
            seen.append((role, prompt))
            (self.tmp / "Evaluation.md").write_text("the audit\n")
            loop.VERDICT.write_text(json.dumps(verdict))
            return "done"
        loop.claude = fake
        return seen


class TestPairSession(PairCase):

    def test_start_opens_the_session_and_shows_the_pages(self):
        (self.tmp / "Design.md").write_text(DESIGN)
        out = self.run_cmd("pair", "start")
        ps = json.loads((self.tmp / "pair-state.json").read_text())
        self.assertEqual(ps["base"],
                         loop.sh("git rev-parse HEAD").stdout.strip())
        self.assertIn("views/status.html", out)
        self.assertIn("decided, not built: output", out)
        self.assertIn("/pair-state.json",
                      (self.tmp / ".gitignore").read_text())
        self.assertTrue((self.tmp / "views" / "status.html").exists())
        # a second start resumes the same session
        self.run_cmd("pair", "start")
        self.assertEqual(json.loads(
            (self.tmp / "pair-state.json").read_text())["base"], ps["base"])

    def test_it_never_shares_a_tree_with_the_driver_or_an_experiment(self):
        self.addCleanup(setattr, loop, "driver_running", loop.driver_running)
        loop.driver_running = lambda root: "pid 4242 since 10:00"
        self.assertIn("a driver is running here",
                      self.dies(self.run_cmd, "pair", "start"))
        loop.driver_running = lambda root: ""
        loop.STATE.write_text(json.dumps({"phase": "iterate"}))
        self.assertIn("an experiment is in flight",
                      self.dies(self.run_cmd, "pair", "start"))
        loop.STATE.unlink()
        loop.GSTATE.write_text(json.dumps(
            {"kind": "goal", "phase": "awaiting_signoff"}))
        self.assertIn("waits for your sign-off",
                      self.dies(self.run_cmd, "pair", "start"))

    def test_the_driver_does_not_start_while_a_session_holds_the_tree(self):
        self.write_goal()
        self.run_cmd("pair", "start")
        self.assertIn("a pair session has held",
                      self.dies(self.run_cmd, "start", "--no-push"))

    def test_end_refuses_uncommitted_work(self):
        self.run_cmd("pair", "start")
        (self.tmp / "src" / "a.py").write_text("x = 3\n")
        self.assertIn("uncommitted work",
                      self.dies(self.run_cmd, "pair", "end", "changed a"))
        self.assertTrue((self.tmp / "pair-state.json").exists())

    def test_end_audits_what_was_committed_and_writes_the_record(self):
        (self.tmp / "Design.md").write_text(DESIGN.replace(
            "plain text and JSON", "plain text"))
        loop.sh("git add -A && git commit -qm design")
        self.run_cmd("pair", "start")
        (self.tmp / "Design.md").write_text(DESIGN)
        self.commit(msg="pair: JSON output")
        seen = self.audit({
            "verdict": "FINDINGS", "summary": "JSON works; one gap",
            "findings": ["defect: --json has no test for an empty file",
                         "fact: the CLI prints ten lines at most",
                         "debt: a long function"],
            "design": [{"component": "output",
                        "evidence": "ran the CLI with --json"}]})
        out = self.run_cmd("pair", "end", "JSON", "output", "as", "well")
        self.assertEqual([r for r, _ in seen], ["evaluator"])
        self.assertIn("Mode 8 -- the audit of a pair session", seen[0][1])
        self.assertIn("output: plain text and JSON", seen[0][1])
        self.assertIn("audit FINDINGS", out)
        self.assertIn("defect: --json has no test", out)
        self.assertFalse((self.tmp / "pair-state.json").exists())
        self.assertFalse((self.tmp / "Evaluation.md").exists())
        self.assertFalse(loop.VERDICT.exists())
        rec = next((self.tmp / "journal").glob("*-pair.md"))
        text = rec.read_text()
        self.assertIn("JSON output as well", text)
        self.assertIn("pair: JSON output", text)
        self.assertIn("verdict: FINDINGS", text)
        self.assertIn("+| output | plain text and JSON", text)
        self.assertIn("Design rows shown built: output", text)
        self.assertTrue((self.tmp / "journal" / "raw" / rec.stem
                         / "Evaluation.md").exists())
        f = loop.findings_read()
        self.assertIn("--json has no test for an empty file",
                      " ".join(t for _, t in f["open"]))
        self.assertIn("ten lines at most",
                      " ".join(t for _, t in f["known"]))
        self.assertNotIn("long function", loop.FINDINGS.read_text())
        self.assertEqual(loop.design_pending(), [])
        # a later session's audit closes what it checked was fixed
        gap = next(i for i, t in f["open"] if "--json has no test" in t)
        self.run_cmd("pair", "start")
        self.commit("x = 4\n", "pair: the empty-file test")
        self.audit({"verdict": "PASS", "summary": "fixed",
                    "resolved": [gap, "K1", "U999"]})
        self.run_cmd("pair", "end", "fixed the gap")
        f = loop.findings_read()
        self.assertNotIn(gap, [i for i, _ in f["open"]])
        self.assertIn(gap, [i for i, _ in f["history"]])
        self.assertTrue(f["known"])
        self.assertIn("pair(loop): fixed the gap",
                      loop.sh("git log -1 --format=%s").stdout)
        self.assertEqual(loop.sh("git status --porcelain").stdout.strip(), "")

    def test_nothing_committed_is_closed_without_an_audit(self):
        self.run_cmd("pair", "start")
        seen = self.audit({"verdict": "PASS"})
        out = self.run_cmd("pair", "end", "we only talked")
        self.assertEqual(seen, [])
        self.assertIn("not audited (nothing was committed)", out)
        self.assertIn("we only talked",
                      next((self.tmp / "journal").glob("*-pair.md")).read_text())

    def test_the_user_may_skip_the_audit_and_the_record_says_so(self):
        self.run_cmd("pair", "start")
        self.commit()
        seen = self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end", "a small fix", "--no-audit")
        self.assertEqual(seen, [])
        self.assertIn("--no-audit, the user's choice",
                      next((self.tmp / "journal").glob("*-pair.md")).read_text())

    def test_the_audit_is_capped(self):
        self.assertEqual(loop.state_file({"kind": "pair"}),
                         self.tmp / "pair-state.json")
        self.assertGreater(loop.PAIR_AUDIT_USD, 0)


class TestPairHook(PairCase):
    """An interactive session has no CDD_ROLE; the marker makes it a
    pair session, and the hook holds it."""

    def verdict(self, tool, tin):
        return hook_verdict(None, tool, tin, None, root=str(self.tmp))

    def path(self, rel):
        return {"file_path": str(self.tmp / rel)}

    def test_without_the_marker_an_interactive_session_is_unrestricted(self):
        self.assertEqual(self.verdict("Write", self.path("Goal.md")), "allow")

    def test_a_pair_session_writes_code_and_the_design_and_commits(self):
        self.run_cmd("pair", "start")
        for rel in ("src/a.py", "tests/test_a.py", "Design.md",
                    "Architecture.md", "README.md"):
            self.assertEqual(self.verdict("Write", self.path(rel)), "allow",
                             rel)
        self.assertEqual(self.verdict(
            "Bash", {"command": "git add -A && git commit -m 'pair: x'"}),
            "allow")
        self.assertEqual(self.verdict(
            "Bash", {"command": "echo x > src/b.py"}), "allow")

    def test_it_is_held_to_what_binds_every_session(self):
        loop.GOAL_MD.write_text(md_contract("Goal", {
            "goal": "g", "budgets": {"max_usd": 5, "max_experiments": 1},
            "reached": [{"metric": "m", "op": ">=", "value": 1,
                         "source": "results/m.json"}],
            "forbid_read": ["data/private"]}))
        self.run_cmd("pair", "start")
        for rel in ("Goal.md", "Findings.md", "journal/x-pair.md",
                    ".claude/hooks/enforce_authority.py", "pair-state.json"):
            self.assertEqual(self.verdict("Write", self.path(rel)), "deny",
                             rel)
        self.assertEqual(self.verdict(
            "Bash", {"command": "git push origin HEAD"}), "deny")
        self.assertEqual(self.verdict(
            "Bash", {"command": "cat data/private/a.txt"}), "deny")
        self.assertEqual(self.verdict(
            "Read", self.path("data/private/a.txt")), "deny")
        self.assertEqual(self.verdict(
            "Bash", {"command": "rm pair-state.json"}), "deny")


class TestPairRun(PairCase):
    """preview.14 (journal/retro-20261210.md, problem 1): a long run
    goes through the driver -- launched detached at a clean commit,
    killed on silence or when asked, its end recorded and audited."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.reap)
        self.run_cmd("pair", "start")

    def script(self, body):
        (self.tmp / "scripts").mkdir(exist_ok=True)
        (self.tmp / "scripts" / "sweep.sh").write_text(body)
        loop.sh("git add -A && git commit -qm 'pair: the sweep'")

    def the_run(self, n=1):
        ps = json.loads((self.tmp / "pair-state.json").read_text())
        return next(r for r in ps["runs"] if r["n"] == n)

    def exits(self, *args):
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd(*args)
        return cm.exception.code

    def test_a_run_is_a_command_at_a_clean_commit(self):
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "sweep.sh").write_text("echo hi\n")
        self.assertIn("commit first", self.dies(
            self.run_cmd, "pair", "run", "--", "bash", "scripts/sweep.sh"))
        self.assertIn("usage: loop.py pair run",
                      self.dies(self.run_cmd, "pair", "run"))
        loop.sh("git add -A && git commit -qm 'pair: the sweep'")
        self.assertIn("--stall-min=<minutes > 0>", self.dies(
            self.run_cmd, "pair", "run", "--stall-min=0", "--", "true"))
        self.assertIn("no run was started",
                      self.dies(self.run_cmd, "pair", "wait", "--min=0"))
        self.assertIn("--min=<0..9>",
                      self.dies(self.run_cmd, "pair", "wait", "--min=30"))

    def test_the_driver_launches_it_and_the_audit_is_told(self):
        self.script("echo step $2\necho 7 > logs/out.txt\n")
        out = self.run_cmd("pair", "run", "--stall-min=5", "--", "bash",
                           "scripts/sweep.sh", "--n", "3")
        self.assertIn("run 1: running", out)
        self.assertIn("silent for 5 min", out)
        out = self.run_cmd("pair", "wait", "--min=1")
        self.assertIn("run 1: finished, exit code 0", out)
        self.assertIn("| step 3", out)
        r = self.the_run()
        self.assertEqual(r["command"], "bash scripts/sweep.sh --n 3")
        self.assertEqual(r["commit"],
                         loop.sh("git rev-parse HEAD").stdout.strip())
        self.assertEqual((self.tmp / "logs" / "out.txt").read_text(), "7\n")
        self.assertEqual((self.tmp / r["log"]).read_text(), "step 3\n")
        self.assertIn("pair_run_end",
                      [e["event"] for e in self.events()])
        seen = self.audit({"verdict": "PASS", "summary": "ok"})
        out = self.run_cmd("pair", "end", "run the sweep;",
                           "not done: the tar into data/")
        prompt = seen[0][1]
        self.assertIn("<<run the sweep; not done: the tar into data/>>",
                      prompt)
        self.assertIn("run 1: finished, exit code 0", prompt)
        self.assertIn("`bash scripts/sweep.sh --n 3` at " + r["commit"][:7],
                      prompt)
        text = next((self.tmp / "journal").glob("*-pair.md")).read_text()
        self.assertIn("## Runs (launched by the driver)", text)
        self.assertIn("- run 1: finished, exit code 0", text)
        self.assertIn("write it under `## Feedback`", out)

    def test_one_token_after_the_dashes_is_a_shell_line(self):
        self.script("true\n")
        self.run_cmd("pair", "run", "--", "echo a && echo b; exit 3")
        self.assertEqual(self.exits("pair", "wait", "--min=1"), 1)
        r = self.the_run()
        self.assertEqual((r["rc"], r["how"]), (3, "FAILED, exit code 3"))
        self.assertEqual((self.tmp / r["log"]).read_text(), "a\nb\n")

    def test_one_at_a_time_and_kill_stops_the_whole_group(self):
        self.script("sleep 60 & sleep 60\n")
        self.run_cmd("pair", "run", "--", "bash", "scripts/sweep.sh")
        pgid = self.the_run()["pgid"]
        self.assertTrue(loop.group_alive(pgid))
        self.assertIn("STILL RUNNING", self.run_cmd("pair", "wait",
                                                    "--min=0"))
        self.assertIn("One run at a time", self.dies(
            self.run_cmd, "pair", "run", "--", "true"))
        self.assertIn("It is still going", self.dies(
            self.run_cmd, "pair", "end", "done"))
        self.assertIn("run 1: killed: `pair kill`",
                      self.run_cmd("pair", "kill"))
        self.assertFalse(loop.group_alive(pgid))
        self.assertIn("no run is going", self.run_cmd("pair", "kill"))
        self.run_cmd("pair", "run", "--", "true")     # a second run
        self.run_cmd("pair", "wait", "--min=1")
        self.assertEqual(self.the_run(2)["rc"], 0)

    def test_a_silent_run_is_killed_on_the_stall_clock(self):
        self.script("echo started\nsleep 60\n")
        self.run_cmd("pair", "run", "--stall-min=0.02", "--", "bash",
                     "scripts/sweep.sh")
        self.assertEqual(self.exits("pair", "wait", "--min=1"), 1)
        r = self.the_run()
        self.assertIn("killed: logs/pair-run-1.log silent", r["how"])
        self.assertFalse(loop.group_alive(r["pgid"]))

    def test_a_run_whose_supervisor_is_gone_is_closed_as_lost(self):
        ps = json.loads((self.tmp / "pair-state.json").read_text())
        ps["runs"] = [{"n": 1, "command": "x", "commit": "abc1234",
                       "started": loop.now(), "t0": loop.time.time() - 600,
                       "log": "logs/pair-run-1.log", "sup": 2 ** 22 + 7,
                       "pgid": 2 ** 22 + 8}]
        (self.tmp / "pair-state.json").write_text(json.dumps(ps))
        self.assertEqual(self.exits("pair", "wait", "--min=0"), 1)
        self.assertIn("lost: its supervisor is gone", self.the_run()["how"])
        self.assertIsNone(self.the_run()["rc"])
        self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end")                   # nothing holds it


SCORER = """import json, sys, time
from pathlib import Path
if Path("slow").exists():
    time.sleep(60)
print(json.dumps({"acc": float((Path(sys.argv[1]) / "acc.txt").read_text())}))
"""
WAY = """import sys, time
from pathlib import Path
acc, out = sys.argv[1], Path(sys.argv[2])
time.sleep(float(sys.argv[3]) if len(sys.argv) > 3 else 0)
(out / "acc.txt").write_text(str(float(acc)))
"""
TRY = ("python3", "scripts/way.py")


class TestExplore(PairCase):
    """preview.15 (journal/retro-20261217-twaiocrv2.md, problem 4): the
    user gives a question and hours; the session tries, the driver
    launches, scores and books each, one audit at the end."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.reap)
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "score.py").write_text(SCORER)
        (self.tmp / "scripts" / "way.py").write_text(WAY)
        (self.tmp / ".gitignore").write_text("logs/\nwork/\n__pycache__/\n")
        self.set_ruler()

    def set_ruler(self):
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"ruler": {"command": "python3 scripts/score.py {out}",
                       "main": "acc", "noise": 0.02}}))
        loop.sh("git add -A && git commit -qm ruler")

    def explore(self, hours="--hours=2"):
        return self.run_cmd("pair", "start", "--explore",
                            "how far does a prompt get?", hours)

    def try_(self, what, acc, *more, mark=None):
        self.run_cmd("pair", "run", "--try", what,
                     *([f"--as={mark}"] if mark else []), "--", *TRY,
                     str(acc), "{out}", *more)
        return self.run_cmd("pair", "wait", "--min=1")

    def rows(self):
        return loop.ruler.rows(self.tmp)

    def test_it_needs_a_question_hours_and_a_ruler(self):
        head = loop.sh("git rev-parse HEAD").stdout
        for args in (("--explore", "--hours=2"), ("--explore", "q"),
                     ("--explore", "q", "--hours=0")):
            self.assertIn("usage: loop.py pair start --explore",
                          self.dies(self.run_cmd, "pair", "start", *args))
        (self.tmp / ".claude" / "cdd.json").write_text("{}")
        self.assertIn("there is none: `loop.py ruler set", self.dies(
            self.run_cmd, "pair", "start", "--explore", "q", "--hours=2"))
        self.assertFalse((self.tmp / "pair-state.json").exists())
        self.assertNotIn("scoreboard", loop.sh("git log --format=%s").stdout)

    def test_every_trial_is_launched_scored_and_booked(self):
        out = self.explore()
        self.assertIn("2.0 of 2 h left for: how far does a prompt get?", out)
        self.assertIn("no simplest scored yet", out)
        self.assertIn("no score of the simplest way", self.dies(
            self.run_cmd, "pair", "run", "--try", "x", "--", *TRY, "0.3",
            "{out}"))
        out = self.try_("one call, no prompt", 0.24, mark="simplest")
        self.assertIn("#1 acc 0.24 -- first (simplest): one call", out)
        self.assertIn("\n  acc 0.24\n  its output: trials/1/\n", out)
        self.assertIn("2.0 of 2 h left", out)
        self.assertIn("-- better: two examples",
                      self.try_("two examples", 0.65))
        self.assertIn("-- same: three examples",
                      self.try_("three examples", 0.66))
        with self.assertRaises(SystemExit):
            self.try_("a broken one", "not-a-number")
        r = self.rows()
        self.assertEqual([x["verdict"] for x in r],
                         ["first", "better", "same", "failed"])
        self.assertEqual([x["n"] for x in r], [1, 2, 3, 4])
        self.assertEqual((r[1]["out"], r[1]["command"], r[1]["by"]),
                         ("trials/2", "python3 scripts/way.py 0.65 trials/2",
                          "trial"))
        self.assertIn("FAILED, exit code 1", r[3]["why"])
        # its scoreboard is not the session's uncommitted work
        self.assertEqual(loop.pair_dirty(), [])
        self.assertIn("an exploration is open", self.dies(
            self.run_cmd, "ruler", "set", "--main=acc", "--noise=0", "--",
            "cat {out}"))
        seen = self.audit({"verdict": "PASS", "summary": "numbers hold",
                           "findings": ["fact: the model reads the examples"]})
        out = self.run_cmd("pair", "end", "two examples it is")
        self.assertIn("a short goal confirms it on data no trial", out)
        prompt = seen[0][1]                 # no commit, and audited
        for want in ("on the question: how far does a prompt get?",
                     "#2 acc 0.65 -- better: two examples",
                     "`python3 scripts/score.py trials/3` still gives the "
                     "best its 0.66", "trials/1` still gives the simplest",
                     "are what they were at the start",
                     "no `fact:` repeats them"):
            self.assertIn(want, prompt)
        f = loop.findings_read()
        known = " ".join(t for _, t in f["known"])
        self.assertIn("how far does a prompt get? -> acc 0.66 (#3: three "
                      "examples); simplest way 0.24 (#1: one call, no "
                      "prompt)", known)
        self.assertIn("the model reads the examples", known)
        self.assertEqual(f["ruled_out"], [])      # #3 is the best row now
        text = next((self.tmp / "journal").glob("*-pair.md")).read_text()
        self.assertIn("## Trials (launched, scored and booked", text)
        self.assertIn("#4 acc no score -- failed: a broken one", text)
        self.assertEqual(loop.sh("git status --porcelain").stdout.strip(), "")
        self.assertIn('"what": "two examples"', loop.sh(
            "git show HEAD:journal/scores.jsonl").stdout)
        # the page says what a trial's number is, and is not
        self.assertIn("a goal on data no trial saw confirms it",
                      (self.tmp / "views" / "status.html").read_text())

    def test_a_number_the_audit_found_unearned_comes_off(self):
        self.explore()
        self.try_("one call", 0.2, mark="simplest")
        self.try_("too good", 1.0)
        self.try_("two examples", 0.6)
        self.audit({"verdict": "FINDINGS", "findings": [
            "defect: trial 2 reads the references"],
            "void": [{"n": 2, "why": "reads the references"}]})
        out = self.run_cmd("pair", "end", "done")
        self.assertIn("best 0.6 (#3 two examples)", out)
        known = loop.findings_read()["known"][0][1]
        self.assertIn("acc 0.6 (#3: two examples)", known)
        self.assertEqual(loop.findings_read()["ruled_out"], [])
        text = next((self.tmp / "journal").glob("*-pair.md")).read_text()
        self.assertIn("#2 acc no score -- void: too good [reads the", text)
        self.assertIn("#3 acc 0.6 -- better: two examples", text)

    def test_what_did_not_win_is_ruled_out(self):
        self.explore()
        self.try_("one call", 0.5, mark="simplest")
        self.try_("bigger pages", 0.3)
        self.try_("two passes", 0.51)
        self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end", "nothing beat it", "--no-audit")
        f = loop.findings_read()
        self.assertIn("bigger pages 0.3 (#2)", f["ruled_out"][0][1])
        self.assertNotIn("two passes", f["ruled_out"][0][1])   # best, in noise
        self.assertIn("-> acc 0.51 (#3: two passes)", f["known"][0][1])

    def test_a_trial_is_a_command_at_a_commit(self):
        self.explore()
        self.try_("one call", 0.2, mark="simplest")
        (self.tmp / "work").mkdir()
        (self.tmp / "work" / "way.py").write_text(WAY)
        for cmd, want in (
                (("python3", "work/way.py", "1", "{out}"),
                 "git does not keep work/way.py"),
                (("python3", "scripts/way.py", "1", "trials/x"),
                 "a fresh directory in place of {out}")):
            self.assertIn(want, self.dies(self.run_cmd, "pair", "run",
                                          "--try", "x", "--", *cmd))
        self.assertIn("usage: loop.py pair run --try", self.dies(
            self.run_cmd, "pair", "run", "--try", "--", *TRY, "1", "{out}"))
        # what it runs was edited under it
        self.run_cmd("pair", "run", "--try", "slow", "--", *TRY, "0.3",
                     "{out}", "1.5")
        (self.tmp / "scripts" / "way.py").write_text(WAY + "# edited\n")
        self.assertIn("!! changed in the tree while it ran: scripts/way.py",
                      self.run_cmd("pair", "wait", "--min=1"))
        self.assertEqual(self.rows()[-1]["changed"], ["scripts/way.py"])

    def test_the_ruler_by_hand_is_refused_while_it_is_open(self):
        """preview.16: what was tried is the driver's to know."""
        def verdict(cmd, role=None):
            return hook_verdict(role, "Bash", {"command": cmd}, None,
                                root=str(self.tmp))
        by_hand = "python3 scripts/score.py /tmp/o"
        self.assertEqual(verdict(by_hand), "allow")     # no exploration yet
        self.run_cmd("pair", "start")
        self.assertEqual(verdict(by_hand), "allow")
        self.explore()
        for cmd in (by_hand, "cd scripts && python3 score.py ../trials/1",
                    "python3 scripts/way.py 1 /tmp/o && python3 "
                    "./scripts/score.py /tmp/o | tail -1",
                    "for i in 1 2; do timeout 60 python3 "
                    "scripts/score.py trials/$i; done",
                    f"python3 {self.tmp}/scripts/score.py x",
                    "bash -c 'python3 scripts/score.py x'",
                    'echo "$(python3 scripts/score.py x)"'):
            self.assertEqual(verdict(cmd), "deny", cmd)
        for cmd in ("cat scripts/score.py", "git add scripts/score.py",
                    "python3 scripts/way.py 1 /tmp/o",
                    "grep -n acc scripts/score.py; ls trials",
                    "echo python3 scripts/score.py x",
                    "python3 .claude/driver/loop.py ruler",
                    "python3 .claude/driver/loop.py pair run --try x -- "
                    "bash -c 'python3 scripts/score.py {out}'"):
            self.assertEqual(verdict(cmd), "allow", cmd)
        self.assertEqual(verdict(by_hand, "evaluator"), "allow")  # the audit

    def test_the_hours_are_the_users(self):
        self.explore()
        ps = json.loads((self.tmp / "pair-state.json").read_text())
        ps["explore"]["until"] = loop.time.time() - 1
        (self.tmp / "pair-state.json").write_text(json.dumps(ps))
        self.assertIn("the 2 h the user gave are spent", self.dies(
            self.run_cmd, "pair", "run", "--try", "x", "--as=simplest", "--",
            *TRY, "1", "{out}"))
        self.assertIn("3.0 of 5 h left", self.explore("--hours=3"))
        self.assertIn("first (simplest)",
                      self.try_("one call", 0.2, mark="simplest"))

    def test_a_kill_reaches_the_ruler_too(self):
        (self.tmp / "slow").write_text("")
        loop.sh("git add -A && git commit -qm slow")
        self.explore()
        self.run_cmd("pair", "run", "--try", "x", "--as=simplest", "--", *TRY,
                     "1", "{out}")
        for _ in range(100):                # it has run and is being scored
            if (self.tmp / "trials" / "1" / "acc.txt").exists():
                break
            loop.time.sleep(0.1)
        loop.time.sleep(1.5)
        self.assertIn("STILL RUNNING",
                      self.run_cmd("pair", "wait", "--min=0"))
        self.assertIn("killed while it was scored",
                      self.run_cmd("pair", "kill"))
        self.assertEqual(self.rows(), [])


class TestPairRecord(PairCase):
    """preview.14 (retro-20261210, problems 5 and 9): what the record
    and the audit are given."""

    def test_no_words_are_none_given_and_never_composed(self):
        self.run_cmd("pair", "start")
        self.commit()
        seen = self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end")
        self.assertIn("as given to the driver: (none given)", seen[0][1])
        self.assertIn("- none", seen[0][1])           # no run either
        text = next((self.tmp / "journal").glob("*-pair.md")).read_text()
        self.assertIn("## Request\n(none given)", text)

    def test_the_goals_draft_is_not_committed_with_the_session(self):
        self.run_cmd("pair", "start")
        self.commit()
        loop.GOAL_MD.write_text("# a draft nobody reviewed\n")
        self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end", "a")
        self.assertEqual(loop.sh("git status --porcelain").stdout.strip(),
                         "?? Goal.md")
        self.assertNotIn("Goal.md", loop.sh(
            "git show --stat --format= HEAD").stdout)

    def test_the_audit_reads_a_design_row_whole(self):
        now = "併發 " + "x" * 230 + " 1／16／128"
        (self.tmp / "Design.md").write_text(DESIGN.replace(
            "plain text and JSON", now))
        loop.sh("git add -A && git commit -qm design")
        self.assertIn("1／16／128", loop.design_prompt())

    def test_the_driver_finds_forbidden_text_the_audit_may_not_read(self):
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"forbid_read": ["private", "bench/*.py"]}))
        (self.tmp / "private").mkdir()
        (self.tmp / "private" / "page.txt").write_text(
            "主旨：有關貴單位函詢事項，\n復如說明，請查照。\n"
            "The quick zebra jumps over the lazy owner near the river.\n"
            "import json\n")
        (self.tmp / "bench").mkdir()
        (self.tmp / "bench" / "train.py").write_text("x = 'a harness line "
                                                     "nobody may read'\n")
        (self.tmp / ".gitignore").write_text("logs/\nprivate/\n")
        loop.sh("git add -A && git commit -qm base2")
        self.run_cmd("pair", "start")
        self.assertEqual(loop.forbidden_copies(
            loop.sh("git rev-parse HEAD").stdout.strip()), [])
        (self.tmp / "tests").mkdir()
        (self.tmp / "tests" / "fixture.txt").write_text(
            "The quick zebra jumps  over the lazy owner near the river.\n")
        (self.tmp / "tests" / "test_a.py").write_text(
            "import json\nTEXT = '有關貴單位函詢事項，復如說明'\nx = 1\n")
        (self.tmp / "bench" / "train.py").write_text("x = 'a harness line "
                                                     "nobody may read'\n"
                                                     "y = 'and one more "
                                                     "harness line here'\n")
        self.commit(msg="pair: tests")
        seen = self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end", "tests")
        for want in ("tests/fixture.txt: 1 added line(s) carry text",
                     "tests/test_a.py: 1 added line(s) carry text",
                     "which you may not read"):
            self.assertIn(want, seen[0][1])
        self.assertNotIn("bench/train.py:", seen[0][1])   # itself forbidden
        text = next((self.tmp / "journal").glob("*-pair.md")).read_text()
        self.assertIn("the driver's comparison with the forbid_read paths: "
                      "tests/", text)

    def test_a_worktree_session_is_compared_with_the_primary_trees_data(
            self):
        """preview.15: a project's data is untracked, so a linked worktree
        does not hold it, and the comparison found nothing to compare."""
        primary = self.tmp.parent / (self.tmp.name + "-primary")
        self.addCleanup(shutil.rmtree, primary, ignore_errors=True)
        (primary / "private").mkdir(parents=True)
        (primary / "private" / "n.txt").write_text(
            "The quick zebra jumps over the lazy owner near the river.\n")
        shutil.rmtree(self.tmp / ".git")
        loop.sh(f"cd {primary} && git init -q . && git -c user.name=t -c "
                f"user.email=t@t commit -q --allow-empty -m base && git "
                f"worktree add -q --no-checkout -b loop {self.tmp}/wt")
        (self.tmp / "wt" / ".git").rename(self.tmp / ".git")
        loop.sh("git worktree repair . 2>/dev/null; git config user.name t; "
                "git config user.email t@t; git add -A; git commit -qm base")
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"forbid_read": [f"{primary}/private"]}))
        base = loop.sh("git rev-parse HEAD").stdout.strip()
        (self.tmp / "src" / "a.py").write_text(
            "T = 'The quick zebra jumps over the lazy owner near the river.'"
            "\n")
        loop.sh("git add -A && git commit -qm copy")
        self.assertEqual(len(loop.forbidden_copies(base)), 1)
        self.assertIn("src/a.py: 1 added line",
                      loop.forbidden_copies(base)[0])

    def test_with_nothing_forbidden_nothing_is_compared(self):
        self.run_cmd("pair", "start")
        self.commit()
        seen = self.audit({"verdict": "PASS"})
        self.run_cmd("pair", "end", "a")
        self.assertNotIn("forbid_read", seen[0][1])
