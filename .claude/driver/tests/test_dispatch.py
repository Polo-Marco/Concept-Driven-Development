"""Model sessions: dispatch, death, other CLIs, effort."""
import contextlib
import io
import json
import os
import subprocess
import sys
import types
import unittest

from harness import DriverCase, FakeClock, loop


# DriverCase stubs require_cli to keep the suite offline; keep a
# handle on the real one so TestAuthGate can exercise it.
REAL_REQUIRE_CLI = loop.require_cli


class TestAuthGate(DriverCase):
    """v8.1: an unauthenticated CLI was invisible. Every session returned
    a normal envelope reading "Not logged in", so the loop burned four
    no-op sessions and escalated with "plan failed contract review
    twice" -- a reason with no relationship to the cause."""

    def setUp(self):
        super().setUp()
        loop.require_cli = REAL_REQUIRE_CLI     # DriverCase stubs it out

    def stub_auth(self, stdout, exc=None):
        real = loop.subprocess

        def run(cmd, **k):
            if exc:
                raise exc
            return types.SimpleNamespace(returncode=0, stdout=stdout,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT,
            DEVNULL=real.DEVNULL, TimeoutExpired=real.TimeoutExpired)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))

    def test_dies_when_not_logged_in(self):
        self.stub_auth('{"loggedIn": false, "authMethod": "none"}')
        with self.assertRaises(SystemExit):
            loop.require_cli()

    def test_passes_when_logged_in(self):
        self.stub_auth('{"loggedIn": true, "authMethod": "oauth"}')
        loop.require_cli()

    def test_dies_when_the_cli_is_missing(self):
        self.stub_auth("", exc=FileNotFoundError())
        with self.assertRaises(SystemExit):
            loop.require_cli()

    def test_unreadable_answer_does_not_block_a_working_loop(self):
        # a future format change must not ground the fleet: the sessions
        # themselves are still the real gate.
        self.stub_auth("some new human-readable output")
        loop.require_cli()


class TestApiErrorIsADeadSession(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 8: an API 529
    reached the driver as valid JSON with `is_error`, so the 8.1.13
    retry never fired and the replan was charged."""

    def stub(self, *stdouts):
        seen = []
        real = loop.subprocess

        def run(*a, **k):
            out = stdouts[len(seen)]
            seen.append(out)
            return types.SimpleNamespace(stdout=out, returncode=0,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_is_error_json_is_redispatched_once_and_billed(self):
        self.write_goal()
        bad = json.dumps({"type": "result", "subtype": "error_during_execution",
                          "is_error": True, "total_cost_usd": 0.5,
                          "result": "API Error: 529 Overloaded"})
        ok = json.dumps({"total_cost_usd": 2.0, "result": "fine"})
        seen = self.stub(bad, ok)
        st = {"spent_usd": 0.0}
        self.assertEqual(loop.claude(st, "planner", "p"), "fine")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.5)
        self.assertFalse(st["session_died"])
        died = [e for e in self.events() if e["event"] == "session_died"]
        self.assertEqual(len(died), 1)
        self.assertIn("529", died[0]["detail"])


class TestEffortAndRoleClocks(DriverCase):
    """2026-09-18 user request: effort per role, passed as --effort;
    each role's sessions, minutes and spend visible in status and the
    journal; every timestamp in Taipei time."""

    def stub(self, stdout):
        seen = []
        real = loop.subprocess

        def run(cmd, **k):
            seen.append(cmd)
            return types.SimpleNamespace(stdout=stdout, returncode=0,
                                         stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        return seen

    def test_effort_is_validated_per_role(self):
        with open(os.devnull, "w") as null:
            real, sys.stderr = sys.stderr, null
            try:
                with self.assertRaises(SystemExit):
                    loop.validate_goal(self.write_goal(
                        effort={"planner": "ultra"}))
                with self.assertRaises(SystemExit):
                    loop.validate_goal(self.write_goal(
                        effort={"driver": "high"}))
            finally:
                sys.stderr = real
        loop.validate_goal(self.write_goal(effort={"planner": "max"}))
        loop.validate_goal(self.write_goal())       # absent = defaults

    def test_effort_reaches_the_cli_and_the_session_event(self):
        self.write_goal(effort={"generator": "xhigh"})
        seen = self.stub(json.dumps({"total_cost_usd": 1.0, "result": "r"}))
        loop.claude({}, "generator", "p")
        cmd = seen[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")
        loop.claude({}, "planner", "p")
        self.assertEqual(seen[1][seen[1].index("--effort") + 1], "high")
        started = [e for e in self.events() if e["event"] == "session"]
        self.assertIn("effort xhigh", started[0]["detail"])

    def test_each_session_is_timed_and_totalled_per_role(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        self.write_goal()
        real = loop.subprocess

        def run(cmd, **k):
            clock.t += 20 * 60                      # a 20-minute session
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 3.0, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        st = {}
        loop.claude(st, "planner", "p")
        loop.claude(st, "planner", "p")
        self.assertEqual(st["roles"]["planner"],
                         {"sessions": 2, "minutes": 40.0, "usd": 6.0})
        self.assertNotIn("session_running", st)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual(len(done), 2)
        self.assertEqual(done[0]["minutes"], 20.0)
        table = "\n".join(loop.role_table(self.write_goal(), st))
        self.assertRegex(table, r"planner\s+claude-opus-5-5\s+high\s+2\s+40m\s+\$6\.00")

    def test_status_shows_the_running_role_and_its_elapsed_time(self):
        clock = FakeClock(step=0.0)
        loop.time = clock
        cfg = self.write_goal()
        st = {"phase": "plan", "session_running": {
            "role": "planner", "started_epoch": clock.t - 20 * 60}}
        table = "\n".join(loop.role_table(cfg, st))
        self.assertIn("<- running 20m", table)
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
        self.assertRegex(text, r"evaluator\s+claude-opus-5-5\s+high\s+3\s+1h15m\s+\$2\.50")

    def test_timestamps_are_on_the_project_clock(self):
        """8.3.0: was hard-wired Asia/Taipei; now .claude/cdd.json."""
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"timezone": "Asia/Kolkata"}))
        self.assertTrue(loop.now().endswith("+05:30"), loop.now())
        loop.event("x")
        self.assertTrue(self.events()[-1]["ts"].endswith("+05:30"))


class TestPromptOnStdin(DriverCase):
    """A 128 KB+ replan prompt on argv hit E2BIG and crashed the driver
    after the replan counter was incremented, in three deployments."""

    def test_prompt_is_passed_as_input_not_as_an_argument(self):
        seen = []
        real = loop.subprocess

        def run(cmd, **k):
            seen.append((cmd, k))
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.1, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        self.write_goal()
        big = "ledger " * 40_000                      # ~280 KB
        loop.claude({}, "planner", big)
        cmd, kwargs = seen[0]
        self.assertEqual(kwargs.get("input"), big)
        self.assertNotIn(big, cmd)
        self.assertEqual(cmd[:2], ["claude", "-p"])
        self.assertTrue(all(len(a) < 128_000 for a in cmd),
                        "no argv element may approach the E2BIG limit")


class TestDispatchFailures(DriverCase):

    def stub(self, fn):
        real = loop.subprocess
        seen = []

        def run(cmd, *a, **k):
            seen.append(cmd)
            return fn(len(seen), cmd)
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT,
            TimeoutExpired=real.TimeoutExpired)
        return seen

    @staticmethod
    def result(**kw):
        out = {"total_cost_usd": 1.0, "result": "fine"}
        out.update(kw)
        return types.SimpleNamespace(stdout=json.dumps(out), stderr="",
                                     returncode=1 if kw.get("is_error")
                                     else 0)

    def test_timeout_expired_is_a_dead_session(self):
        """subprocess.run(timeout=) raised straight through claude() and
        out of the driver. A session that used its whole timeout is not
        bought a second one."""
        def boom(n, cmd):
            raise subprocess.TimeoutExpired(cmd, 7200)
        seen = self.stub(boom)
        st = {"spent_usd": 0.0}
        self.write_goal()
        self.assertEqual(loop.claude(st, "evaluator", "p"), "")
        self.assertTrue(st["session_died"])
        self.assertIn("timed out", st["session_died_why"])
        self.assertEqual(len(seen), 1)

    def test_budget_exhausted_is_not_redispatched(self):
        """`error_max_budget_usd` read as a dead session: 30 s later the
        same prompt met the same cap and was paid for again."""
        seen = self.stub(lambda n, cmd: self.result(
            is_error=True, subtype="error_max_budget_usd",
            total_cost_usd=3.0, result=None))
        st = {"spent_usd": 0.0}
        self.write_goal()
        loop.claude(st, "generator", "p")
        self.assertEqual(len(seen), 1)
        self.assertEqual(st["spent_usd"], 3.0)
        self.assertTrue(st["session_died"])
        self.assertIn("max_usd", st["session_died_why"])

    def test_argv_caps_the_session_at_what_the_loop_has_left(self):
        seen = self.stub(lambda n, cmd: self.result())
        self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        loop.claude({"spent_usd": 4.0}, "planner", "p")
        cmd = seen[0]
        self.assertIn("--max-budget-usd", cmd)
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "6.00")

    def test_errored_session_counts_in_roles(self):
        """An errored-but-parsed session was billed to spent_usd and not
        to its role, so the journal's role table under-reported."""
        seen = self.stub(lambda n, cmd: self.result(
            is_error=True, total_cost_usd=0.5, result="API Error")
            if n == 1 else self.result(total_cost_usd=2.0))
        st = {"spent_usd": 0.0}
        self.write_goal()
        loop.claude(st, "evaluator", "p")
        self.assertEqual(len(seen), 2)
        self.assertEqual(st["spent_usd"], 2.5)
        self.assertEqual(st["roles"]["evaluator"]["usd"], 2.5)

    def test_session_done_carries_the_token_counts(self):
        self.stub(lambda n, cmd: self.result(usage={
            "input_tokens": 10, "cache_creation_input_tokens": 700,
            "cache_read_input_tokens": 5000, "output_tokens": 30}))
        self.write_goal()
        loop.claude({"spent_usd": 0.0}, "evaluator", "p")
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertEqual(done[0]["tokens"],
                         {"input": 10, "cache_write": 700,
                          "cache_read": 5000, "output": 30})


class TestOtherCliDispatch(DriverCase):
    """8.3.0: the envelope each CLI really printed (cli_contract.sh,
    Cursor 2026.12.01, agy 1.5.21), read as Claude's."""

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

    def stub(self, stdout, seen):
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda cmd, **k: (seen.append((cmd, k.get("input"))) or
                                  types.SimpleNamespace(stdout=stdout,
                                                        stderr="",
                                                        returncode=0)),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))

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
        seen = []
        self.stub(self.CURSOR, seen)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        st = {"spent_usd": 1.0}
        self.assertEqual(loop.claude(st, "evaluator", "audit this"), "DONE")
        cmd, stdin = seen[0]
        self.assertEqual(cmd[:2], ["agent", "-p"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "grok-4.7-high")
        self.assertNotIn("--max-budget-usd", cmd)
        self.assertTrue(stdin.startswith("# evaluator"))  # role file leads
        self.assertTrue(stdin.endswith("audit this"))
        self.assertEqual(st["spent_usd"], 1.0)
        done = [e for e in self.events() if e["event"] == "session_done"]
        self.assertIn("unmetered: cursor", done[-1]["detail"])

    def test_agy_session_takes_the_prompt_on_stdin(self):
        seen = []
        self.stub(self.AGY, seen)
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="agy:gemini-4-hydrogen-low"))
        self.assertEqual(loop.claude({}, "evaluator", "tail"), "DONE\n")
        cmd, stdin = seen[0]
        self.assertEqual(cmd[0], "agy")
        self.assertNotIn("--mode", cmd)
        msg = json.loads(stdin)
        self.assertEqual(msg["event"], "user")
        self.assertTrue(msg["message"]["content"].endswith("tail"))


class TestPreview3AgyEffort(unittest.TestCase):
    """An agy model ID that names its effort gets no --effort flag."""

    def test_the_id_wins(self):
        cmd, _ = loop.other_cli("agy", "gemini-4-hydrogen-high", "medium",
                                "evaluator", "p")
        self.assertNotIn("--effort", cmd)
        cmd, _ = loop.other_cli("agy", "gemini-pro-orchestrator", "medium",
                                "evaluator", "p")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")

