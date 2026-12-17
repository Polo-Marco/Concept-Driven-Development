"""Model sessions: dispatch, death, other CLIs, effort."""
import contextlib
import io
import json
import shutil
import subprocess
import types

from harness import DriverCase, FakeClock, loop, md_contract


# DriverCase stubs require_cli to keep the suite offline; keep a
# handle on the real one so TestAuthGate can exercise it.
REAL_REQUIRE_CLI = loop.require_cli


def envelope(**kw):
    out = {"total_cost_usd": 1.0, "result": "fine"}
    out.update(kw)
    return json.dumps(out)


class SessionCase(DriverCase):

    def stub_run(self, answer):
        """loop.subprocess.run(cmd, **k) -> answer(n, cmd, k): a stdout
        string, a SimpleNamespace, or an exception it raises. Returns
        the (cmd, kwargs) of every call."""
        real, seen = loop.subprocess, []

        def run(cmd, **k):
            seen.append((cmd, k))
            out = answer(len(seen), cmd, k)
            if isinstance(out, str):
                out = types.SimpleNamespace(stdout=out, stderr="",
                                            returncode=0)
            return out
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT,
            DEVNULL=real.DEVNULL, TimeoutExpired=real.TimeoutExpired)
        self.addCleanup(setattr, loop, "subprocess", real)
        return seen


class TestAuthGate(SessionCase):
    """require_cli(): a CLI that is missing or logged out stops gate 1;
    an answer it cannot read does not."""

    def setUp(self):
        super().setUp()
        loop.require_cli = REAL_REQUIRE_CLI     # DriverCase stubs it out

    def test_auth(self):
        for answer, dies in (
                ('{"loggedIn": false, "authMethod": "none"}', True),
                ('{"loggedIn": true, "authMethod": "oauth"}', False),
                ("some new human-readable output", False)):
            self.stub_run(lambda n, cmd, k, a=answer: a)
            if dies:
                with self.assertRaises(SystemExit), \
                        contextlib.redirect_stderr(io.StringIO()):
                    loop.require_cli()
            else:
                loop.require_cli()

        def missing(n, cmd, k):
            raise FileNotFoundError()
        self.stub_run(missing)
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            loop.require_cli()


class TestDispatch(SessionCase):
    """claude(): the command line, the prompt on stdin, billing, and a
    session that died or errored."""

    def test_an_errored_session_is_redispatched_once_and_billed(self):
        self.write_goal()
        seen = self.stub_run(lambda n, cmd, k: envelope(
            type="result", subtype="error_during_execution", is_error=True,
            total_cost_usd=0.5, result="API Error: 529 Overloaded")
            if n == 1 else envelope(total_cost_usd=2.0))
        st = {"spent_usd": 0.0}
        self.assertEqual(loop.claude(st, "evaluator", "p"), "fine")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.5)
        self.assertEqual(st["roles"]["evaluator"]["usd"], 2.5)
        self.assertFalse(st["session_died"])
        died = [e for e in self.events() if e["event"] == "session_died"]
        self.assertEqual(len(died), 1)
        self.assertIn("529", died[0]["detail"])

    def test_a_timeout_is_a_dead_session_not_redispatched(self):
        def boom(n, cmd, k):
            raise subprocess.TimeoutExpired(cmd, 7200)
        seen = self.stub_run(boom)
        st = {"spent_usd": 0.0}
        self.write_goal()
        self.assertEqual(loop.claude(st, "evaluator", "p"), "")
        self.assertTrue(st["session_died"])
        self.assertIn("timed out", st["session_died_why"])
        self.assertEqual(len(seen), 1)

    def test_an_exhausted_budget_is_not_redispatched(self):
        seen = self.stub_run(lambda n, cmd, k: envelope(
            is_error=True, subtype="error_max_budget_usd",
            total_cost_usd=3.0, result=None))
        st = {"spent_usd": 0.0}
        self.write_goal()
        loop.claude(st, "generator", "p")
        self.assertEqual(len(seen), 1)
        self.assertEqual(st["spent_usd"], 3.0)
        self.assertTrue(st["session_died"])
        self.assertIn("max_usd", st["session_died_why"])

    def test_the_command_line(self):
        self.write_goal(budgets={"max_iterations": 8, "max_usd": 10},
                        effort={"generator": "xhigh"})
        seen = self.stub_run(lambda n, cmd, k: envelope())
        big = "ledger " * 40_000                      # ~280 KB
        loop.claude({"spent_usd": 4.0}, "planner", big)
        loop.claude({}, "generator", "p")
        cmd, k = seen[0]
        self.assertEqual(cmd[:2], ["claude", "-p"])
        # the prompt travels on stdin: argv hit E2BIG
        self.assertEqual(k.get("input"), big)
        self.assertTrue(all(len(a) < 128_000 for a in cmd))
        # capped at what the loop has left
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "6.00")
        # the final evaluation may run past the cap by its reserve
        with loop.final_evaluation():
            loop.claude({"spent_usd": 10.0}, "planner", "p")
        self.assertEqual(seen[-1][0][seen[-1][0].index(
            "--max-budget-usd") + 1], "1.00")
        loop.claude({"spent_usd": 10.0}, "planner", "p")
        self.assertEqual(seen[-1][0][seen[-1][0].index(
            "--max-budget-usd") + 1], "0.01")
        # preview.16: the audit that closes an experiment spends what the
        # goal has left, and only that one
        loop.save(loop.GSTATE, {"kind": "goal", "caps": {"max_usd": 18}})
        with loop.closing_audit():
            loop.claude({"spent_usd": 10.5}, "evaluator", "p")
        loop.claude({"spent_usd": 10.5}, "evaluator", "p")
        self.assertEqual([c[c.index("--max-budget-usd") + 1]
                          for c, _k in seen[-2:]], ["7.50", "0.01"])
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        cmd = seen[1][0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")
        started = [e for e in self.events() if e["event"] == "session"]
        self.assertIn("effort xhigh", started[1]["detail"])

    def test_effort_is_validated_per_role(self):
        for effort in ({"planner": "ultra"}, {"driver": "high"}):
            self.dies(loop.validate_goal, self.write_goal(effort=effort))
        loop.validate_goal(self.write_goal(effort={"planner": "max"}))

    def test_session_done_carries_the_token_counts(self):
        self.stub_run(lambda n, cmd, k: envelope(usage={
            "input_tokens": 10, "cache_creation_input_tokens": 700,
            "cache_read_input_tokens": 5000, "output_tokens": 30}))
        self.write_goal()
        loop.claude({"spent_usd": 0.0}, "evaluator", "p")
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual(done[0]["tokens"],
                         {"input": 10, "cache_write": 700,
                          "cache_read": 5000, "output": 30})


class TestSessionsLeaveGitAlone(SessionCase):
    """git_marks() / git_restore() around every session (twaiOcrV2 e06:
    a suite run with GIT_DIR exported committed into the real repo)."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q -b loop . && git config user.name t && "
                "git config user.email t@t && git commit -q --allow-empty "
                "-m base")
        self.base = loop.sh("git rev-parse HEAD").stdout.strip()
        self.config = (self.tmp / ".git" / "config").read_bytes()

    def test_what_a_session_did_to_git_is_put_back(self):
        (self.tmp / "src.py").write_text("kept = 1\n")    # its real work

        def suite_with_git_dir(n, cmd, k):
            git = f"GIT_DIR={self.tmp}/.git GIT_WORK_TREE={self.tmp}"
            subprocess.run(f"cd /tmp && for i in 1 2 3; do {git} git "
                           f"commit -q --allow-empty -m x; done; {git} git "
                           f"config core.worktree /tmp/p_e06; {git} git "
                           f"checkout -q -b junk", shell=True)
            return envelope(total_cost_usd=1.0)
        self.stub_run(suite_with_git_dir)
        loop.claude({}, "planner", "p")
        self.assertEqual(loop.git_sh("git symbolic-ref HEAD").stdout.strip(),
                         "refs/heads/loop")
        self.assertEqual(loop.git_sh("git rev-parse HEAD").stdout.strip(),
                         self.base)
        self.assertEqual((self.tmp / ".git" / "config").read_bytes(),
                         self.config)
        self.assertTrue((self.tmp / "src.py").exists())
        ev = [e for e in self.events() if e["event"] == "git_restored"]
        self.assertEqual(len(ev), 1)
        for part in ("planner", "config restored", "HEAD back on "
                     "refs/heads/loop", "3 commit(s) taken off loop"):
            self.assertIn(part, ev[0]["detail"])

    def test_a_session_that_leaves_git_alone_leaves_no_event(self):
        self.stub_run(lambda n, cmd, k: envelope(total_cost_usd=1.0))
        loop.claude({}, "planner", "p")
        self.assertNotIn("git_restored", [e["event"] for e in self.events()])
        shutil.rmtree(self.tmp / ".git")                   # no repo, no guard
        self.assertEqual(loop.git_marks(), {})
        self.assertEqual(loop.git_restore({}, "planner"), [])


class TestRoleClocks(SessionCase):
    """Each role's sessions, minutes and spend: in the state, status and
    the journal; stamps on the project's clock."""

    def test_each_session_is_timed_and_totalled_per_role(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        self.write_goal()

        def twenty_minutes(n, cmd, k):
            clock.t += 20 * 60
            return envelope(total_cost_usd=3.0)
        self.stub_run(twenty_minutes)
        st = {}
        loop.claude(st, "planner", "p")
        loop.claude(st, "planner", "p")
        self.assertEqual(st["roles"]["planner"],
                         {"sessions": 2, "minutes": 40.0, "usd": 6.0,
                          "models": {"claude-opus-5-5": 2}})
        self.assertNotIn("session_running", st)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual([d["minutes"] for d in done], [20.0, 20.0])
        table = "\n".join(loop.role_table(self.write_goal(), st))
        self.assertRegex(table, r"planner\s+claude-opus-5-5\s+high\s+2\s+40m"
                                r"\s+\$6\.00")

    def test_the_goal_record_counts_every_role_on_the_models_that_ran(self):
        """twaiOcrV2 retro: experiment records showed the Strategist at 0
        sessions and one model per role after a mid-goal change."""
        cfg = self.write_goal()
        exp_roles = {"planner": {"sessions": 2, "minutes": 9.0, "usd": 4.0,
                                 "models": {"fable": 1, "opus": 1}}}
        gs = {"roles": {"strategist": {"sessions": 1, "minutes": 1.0,
                                       "usd": 1.0, "models": {"opus": 1}},
                        "evaluator_panel": {"sessions": 2, "minutes": 3.0,
                                            "usd": 0.5,
                                            "models": {"opus": 1, "grok": 1}}},
              "experiments": [{"roles": exp_roles}, {"roles": exp_roles}]}
        roles = loop.goal_roles(gs)
        self.assertEqual(roles["planner"]["sessions"], 4)
        self.assertEqual(roles["planner"]["models"], {"fable": 2, "opus": 2})
        table = "\n".join(loop.role_table(cfg, {"roles": roles}, live=False))
        self.assertRegex(table, r"planner\s+fable\+opus\s+\S+\s+4\s")
        self.assertRegex(table, r"strategist\s+opus\s+\S+\s+1\s")
        # preview.8: the panel has its row
        self.assertRegex(table, r"evaluator_panel\s+opus\+grok\s+\S+\s+2\s")
        record = "\n".join(loop.role_table(cfg, {"roles": exp_roles},
                                           live=False))
        self.assertIn("strategist      (runs per goal: see the goal record)",
                      record)

    def test_status_shows_the_running_role_and_its_elapsed_time(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        cfg = self.write_goal()
        st = {"phase": "plan", "session_running": {
            "role": "planner", "started_epoch": clock.t - 20 * 60}}
        self.assertIn("<- running 20m", "\n".join(loop.role_table(cfg, st)))
        loop.save(loop.STATE, st)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_status(cfg)
        self.assertIn("roles", out.getvalue())
        self.assertIn("<- running 20m", out.getvalue())

    def test_the_journal_carries_the_role_table(self):
        cfg = self.write_goal(type="build")
        st = {"phase": "done", "iteration": 1,
              "started": "2026-07-31T10:22:18+08:00",
              "started_epoch": loop.time.time(),
              "roles": {"evaluator": {"sessions": 3, "minutes": 75.5,
                                      "usd": 2.5}}}
        text = loop.write_journal(cfg, st).read_text()
        self.assertRegex(text, r"evaluator\s+claude-opus-5-5\s+high\s+3\s+"
                               r"1h15m\s+\$2\.50")

    def test_timestamps_are_on_the_project_clock(self):
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"timezone": "Asia/Kolkata"}))
        self.assertTrue(loop.now().endswith("+05:30"), loop.now())
        loop.event("x")
        self.assertTrue(self.events()[-1]["ts"].endswith("+05:30"))


class TestOtherCliDispatch(SessionCase):
    """Cursor's `agent` and agy: the envelope each really printed
    (cli_contract.sh), read as Claude's."""

    CURSOR = json.dumps({"type": "result", "subtype": "success",
                         "is_error": False, "result": "DONE",
                         "usage": {"inputTokens": 14460, "outputTokens": 182,
                                   "cacheReadTokens": 13952,
                                   "cacheWriteTokens": 0}})
    AGY = "\n".join(json.dumps(e) for e in (
        {"event": "init", "init": {"model": "gemini-4-hydrogen-low"}},
        {"event": "step_update", "step_update": {"state": "DONE"}},
        {"event": "result", "result": {"status": "SUCCESS",
                                       "response": "DONE\n",
                                       "usage": {"input_tokens": 10170,
                                                 "output_tokens": 26,
                                                 "cache_read_tokens": 5}}}))

    def test_results_read_as_claude_envelopes(self):
        out = loop.session_result("agent", self.CURSOR)
        self.assertEqual((out["result"], out["is_error"],
                          out["usage"]["input_tokens"],
                          out["total_cost_usd"]), ("DONE", False, 14460, 0.0))
        out = loop.session_result("agy", self.AGY)
        self.assertEqual((out["result"], out["is_error"],
                          out["usage"]["output_tokens"]),
                         ("DONE\n", False, 26))
        bad = json.dumps({"event": "result", "result": {
            "status": "ERROR", "error": "empty prompt",
            "finished_reason": "error"}})
        out = loop.session_result("agy", bad)
        self.assertTrue(loop.session_errored(out))
        self.assertIn("empty prompt", out["result"])
        self.assertIsNone(loop.session_result("agy", "garbage"))

    def test_cursor_session(self):
        seen = self.stub_run(lambda n, cmd, k: self.CURSOR)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        st = {"spent_usd": 1.0}
        self.assertEqual(loop.claude(st, "evaluator", "audit this"), "DONE")
        cmd, k = seen[0]
        self.assertEqual(cmd[:2], ["agent", "-p"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "grok-4.7-high")
        self.assertNotIn("--max-budget-usd", cmd)
        self.assertTrue(k["input"].startswith("# evaluator"))  # role file
        self.assertTrue(k["input"].endswith("audit this"))
        self.assertEqual(st["spent_usd"], 1.0)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertIn("unmetered: cursor", done[-1]["detail"])

    def test_agy_session_takes_the_prompt_on_stdin(self):
        seen = self.stub_run(lambda n, cmd, k: self.AGY)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="agy:gemini-4-hydrogen-low"))
        self.assertEqual(loop.claude({}, "evaluator", "tail"), "DONE\n")
        cmd, k = seen[0]
        self.assertEqual(cmd[0], "agy")
        self.assertNotIn("--mode", cmd)
        msg = json.loads(k["input"])
        self.assertEqual(msg["event"], "user")
        self.assertTrue(msg["message"]["content"].endswith("tail"))

    def test_an_agy_model_id_that_names_its_effort_wins(self):
        cmd, _ = loop.other_cli("agy", "gemini-4-hydrogen-high", "medium",
                                "evaluator", "p")
        self.assertNotIn("--effort", cmd)
        cmd, _ = loop.other_cli("agy", "gemini-pro-orchestrator", "medium",
                                "evaluator", "p")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")


class TestLanguage(SessionCase):
    """preview.14 (retro-20261210 R9): every role is told the language
    the owner reads; what the driver parses stays as specified."""

    def test_the_prompt_names_the_owners_language(self):
        self.write_goal()
        seen = self.stub_run(lambda n, cmd, k: envelope())
        loop.claude({}, "evaluator", "audit this")
        self.assertEqual(seen[0][1]["input"], "audit this")
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"language": "Traditional Chinese (Taiwan)"}))
        loop.claude({}, "planner", "plan this")
        sent = seen[1][1]["input"]
        self.assertTrue(sent.startswith("plan this\n\nThe owner reads "
                                        "Traditional Chinese (Taiwan)."))
        for kept in ("`**Boundary:**`", "JSON keys", "`defect:`", "PASS"):
            self.assertIn(kept, sent)

    def test_the_prompt_names_what_the_user_forbade(self):
        """preview.16: a session is told, not left to a denial."""
        self.write_goal()
        seen = self.stub_run(lambda n, cmd, k: envelope())
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"forbid_read": ["data/heldout"], "forbid_text": ["curl "]}))
        loop.GOAL_MD.write_text(md_contract("G", {
            "forbid_read": ["data/heldout"],
            "forbid_write": [f"w{k}" for k in range(15)]}))
        loop.claude({}, "planner", "plan this")
        sent = seen[0][1]["input"]
        self.assertIn("- `data/heldout`: nobody opens, searches or lists it",
                      sent)
        self.assertIn("`w11` and 3 more (Goal.md, .claude/cdd.json): nobody "
                      "writes it", sent)
        self.assertNotIn("w12", sent)
        self.assertIn("- `curl `: in no command, and in no file but a "
                      "contract, a plan or an audit", sent)
