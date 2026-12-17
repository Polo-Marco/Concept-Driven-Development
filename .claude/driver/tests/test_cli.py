"""The driver's commands and records: start, stop, status, init, budgets,
the journal, the manifest."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime
from pathlib import Path

from harness import (
    DriverCase, FAST_REAL_TIME, FakeClock, HERE, PLAN, hook_verdict,
    install_machinery, loop, md_contract, use_root)


def status(cfg):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        loop.phase_status(cfg)
    return buf.getvalue()


class TestBudgets(DriverCase):
    """budget_exceeded() and reload_budgets(): caps are read, raised mid
    loop, merged, and never a back door to the criteria."""

    def test_each_cap_trips(self):
        for st, budgets, want in (
                ({"spent_usd": 4.9}, {"max_usd": 5}, ""),
                ({"spent_usd": 5.0}, {"max_usd": 5}, "max_usd"),
                ({"gpu_hours": 2.1}, {"max_gpu_hours": 2}, "max_gpu_hours"),
                ({"gpu_hours": 0.0}, {"max_gpu_hours": 0}, ""),  # 0: no cap
                ({"gpu_hours": 9.0}, {"max_gpu_hours": 0}, ""),
                ({"iteration": 8}, {"max_iterations": 8}, "max_iterations"),
                ({"replans": 4}, {"max_replans": 3}, "max_replans")):
            self.assertEqual(loop.budget_exceeded(st, {"budgets": budgets}),
                             want, (st, budgets))

    def test_a_raised_cap_is_merged_in_mid_loop(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        loop.reload_budgets(cfg)
        self.assertNotIn("budgets_updated",
                         [e["event"] for e in self.events()])  # unchanged
        self.write_goal(budgets={"max_iterations": 12},
                        criteria=[{"metric": "acc", "op": ">", "value": 0.9,
                                   "source": "results/out.json"}])
        loop.reload_budgets(cfg)
        # a dropped key keeps its cap; the criteria are not reloaded
        self.assertEqual(cfg["budgets"],
                         {"max_iterations": 12, "max_usd": 10})
        self.assertEqual(cfg["criteria"][0]["value"], 0.0)
        self.assertIn("budgets_updated", [e["event"] for e in self.events()])

    def test_a_bad_file_or_cap_keeps_the_caps(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        self.write_goal(budgets={"max_iterations": 8, "max_usd": "20"})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 10)
        self.assertIn("budgets_rejected", [e["event"] for e in self.events()])
        loop.EXPERIMENT.write_text("## Contract\n```json\n{not json\n```\n")
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 10)

    def replan(self, replans):
        calls = []
        loop.claude = lambda _st, role, *a, **k: calls.append(role) or ""
        (self.tmp / "Plan.md").write_text(PLAN)
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_replans": 3})
        st = self.iterate_state(replans=replans, phase="plan")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                loop.phase_plan(cfg, st, "the premise was wrong")
        except SystemExit:
            pass
        return calls

    def test_a_replan_past_the_cap_buys_no_planner(self):
        self.assertEqual(self.replan(4), [])
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("max_replans", esc[0]["detail"])
        self.assertEqual(loop.load(loop.STATE, {}).get("replan_reason"),
                         "the premise was wrong")
        self.assertEqual(self.replan(3), ["planner"])


class TestRuntimeClock(DriverCase):
    """max_wall_hours meters driver runtime, not the calendar."""

    def test_hours_spent_working_are_billed(self):
        loop.time = FakeClock()
        st = {}
        loop.clock_start(st)
        loop.time.t += 3 * 3600
        self.assertAlmostEqual(loop.wall_hours(st), 3.0, places=3)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}),
            "max_wall_hours")

    def test_time_between_runs_is_not_billed(self):
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        st = {"run_hours": 0.4, "run_epoch": None,
              "started_epoch": 1_000_000.0}
        self.assertAlmostEqual(loop.wall_hours(st), 0.4, places=3)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}), "")

    def test_a_dead_run_is_closed_at_its_last_event(self):
        t0 = 1_000_000.0
        loop.EVENTS.write_text("")
        os.utime(loop.EVENTS, (t0 + 1800, t0 + 1800))   # died at +30min
        st = {"run_epoch": t0, "run_hours": 0.0}
        loop.time = FakeClock(start=t0 + 20 * 3600)     # read 20h later
        self.assertAlmostEqual(loop.wall_hours(st, live=False), 0.5,
                               places=2)
        self.assertAlmostEqual(loop.wall_hours(st), 20.0, places=1,
                               msg="a LIVE driver is billed to now")
        loop.clock_stop(st)
        self.assertIsNone(st["run_epoch"])
        st = {"run_epoch": t0, "run_hours": 0.0}        # resumed later
        loop.clock_start(st)
        self.assertAlmostEqual(st["run_hours"], 0.5, places=2)

    def test_status_separates_calendar_age_from_metered_runtime(self):
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        loop.save(loop.STATE, {"phase": "gate", "iteration": 1,
                               "started": "2026-07-31T05:04:00+00:00",
                               "started_epoch": 1_000_000.0,
                               "run_hours": 0.4, "run_epoch": None})
        out = status(self.write_goal(budgets={
            "max_iterations": 8, "max_usd": 10, "max_wall_hours": 2}))
        self.assertIn("30.0h ago", out)
        self.assertIn("runtime     0.4h / 2.0h", out)


class TestStart(DriverCase):
    """`loop.py start` / `stop`: a detached driver, one per tree."""

    def setUp(self):
        super().setUp()
        d = self.tmp / ".claude" / "driver"
        d.mkdir(parents=True, exist_ok=True)
        (d / "loop.py").write_text("#")
        loop.time = FakeClock()                 # skip the liveness wait

    def capture_launch(self, survives=True):
        """Intercept ONLY the driver's launch; preflight and git go
        through subprocess for real."""
        seen = {}
        real = loop.subprocess

        def popen(cmd, **k):
            if isinstance(cmd, list) and ".claude/driver/loop.py" in cmd:
                seen.update(cmd=cmd, **k)
                return types.SimpleNamespace(
                    pid=4242, poll=lambda: None if survives else 1)
            return real.Popen(cmd, **k)
        loop.subprocess = types.SimpleNamespace(
            run=real.run, Popen=popen, STDOUT=real.STDOUT,
            DEVNULL=real.DEVNULL, TimeoutExpired=real.TimeoutExpired)
        self.addCleanup(setattr, loop, "subprocess", real)
        return seen

    def start_refused(self, cfg, allow_here=True):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.phase_start(cfg, allow_here=allow_here)
        return err.getvalue()

    def test_slug_and_notify_gap(self):
        self.assertEqual(loop.slug({"goal": "Run TMMLU+ & write report"}),
                         "run-tmmlu-write-report")
        self.assertEqual(loop.slug({}), "loop")
        self.assertEqual(loop.slug({"goal": "!!!"}), "loop")
        self.assertIn("notify.sh", loop.notify_gap())
        loop.NOTIFY.parent.mkdir(parents=True, exist_ok=True)
        loop.NOTIFY.write_text("#")
        self.assertEqual(loop.notify_gap(), "")

    def test_launches_detached_with_the_project_dir_pinned(self):
        seen = self.capture_launch()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_start({"goal": "toy goal"}, allow_here=True)
        self.assertEqual(seen["cmd"][1:], [".claude/driver/loop.py",
                                           "--here"])
        self.assertTrue(seen["start_new_session"])
        self.assertEqual(seen["cwd"], str(self.tmp))
        # an inherited CLAUDE_PROJECT_DIR would point at the PRIMARY tree
        self.assertEqual(seen["env"]["CLAUDE_PROJECT_DIR"], str(self.tmp))
        self.assertTrue(seen["stdout"].name.endswith("logs/driver.log"))
        self.assertIn("tail -f", out.getvalue())
        self.assertIn("loop.py stop", out.getvalue())
        self.assertNotIn("tmux", out.getvalue())

    def test_what_start_refuses(self):
        seen = self.capture_launch()
        # a failing preflight, before anything is created
        self.start_refused({"goal": "toy goal", "preflight": [
            {"name": "impossible", "run": "exit 1"}]})
        # a tree whose driver is running
        loop.hold_driver_lock()
        self.assertIn("already running",
                      self.start_refused({"goal": "toy goal"}))
        self._drop_driver_locks()
        # a target without the machinery
        (self.tmp / ".claude" / "driver" / "loop.py").unlink()
        self.start_refused({"goal": "toy goal"})
        self.assertNotIn("cmd", seen, "the driver must not be launched")

    def test_a_driver_that_dies_immediately_is_reported(self):
        self.capture_launch(survives=False)
        (self.tmp / "logs" / "driver.log").write_text(
            "!! LOOP NOT STARTED\nPreflight failed.\n")
        self.start_refused({"goal": "toy goal"})

    def test_start_refuses_another_goals_unfinished_loop(self):
        seen = self.capture_launch()
        target = self.tmp.parent / f"{self.tmp.name}-loop"
        target.mkdir()
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        (target / "goal-state.json").write_text("{}")
        goal_a = md_contract("Goal", {"goal": "goal A"})
        (target / "Goal.md").write_text(goal_a)
        self.assertIn("'goal A'", self.start_refused({"goal": "goal B"},
                                                     allow_here=False))
        self.assertNotIn("cmd", seen)
        self.assertEqual((target / "Goal.md").read_text(), goal_a)
        # the same goal, or a signed-off loop, is not refused
        (target / "goal-state.json").unlink()
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal B"}), "")
        (target / "goal-state.json").write_text("{}")
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal A"}), "")

    def test_start_needs_push_or_your_word_that_you_will_watch(self):
        seen = self.capture_launch()
        self.write_goal()
        (self.tmp / loop.GOAL_REVIEW).write_text(json.dumps(
            {"hash": loop.goal_hash(), "verdict": "OK"}))
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_cmd("start", "--here")
        self.assertIn("start --no-push", err.getvalue())
        self.assertNotIn("cmd", seen)
        self.run_cmd("start", "--here", "--no-push")
        self.assertIn("cmd", seen)

    def test_one_driver_per_tree(self):
        loop.hold_driver_lock()
        self.assertRegex(loop.driver_running(), r"^pid \d+ since ")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.hold_driver_lock()
        self.assertIn("already running in this tree", err.getvalue())
        self._drop_driver_locks()
        self.assertEqual(loop.driver_running(), "")
        loop.hold_driver_lock()                 # free again once released
        self._drop_driver_locks()
        code = ("import sys; sys.argv=['x']; sys.path.insert(0, %r); "
                "import loop; loop.ROOT=loop.Path(%r); loop.hold_driver_lock()"
                % (str(HERE), str(self.tmp)))
        r = subprocess.run([sys.executable, "-c", code], text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(loop.driver_running(), "", "released when it dies")

    def test_stop_ends_the_driver_and_its_session(self):
        code = ("import sys, time; sys.argv=['x']; sys.path.insert(0, %r); "
                "import loop; loop.ROOT=loop.Path(%r); loop.hold_driver_lock();"
                " print('up', flush=True); time.sleep(60)"
                % (str(HERE), str(self.tmp)))
        proc = subprocess.Popen([sys.executable, "-c", code], text=True,
                                stdout=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "up")
        loop.time = FAST_REAL_TIME              # the stop waits for real
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_stop()
        self.assertIn(f"stopped the driver (pid {proc.pid})", out.getvalue())
        self.assertIsNotNone(proc.wait(timeout=10))
        self.assertEqual(loop.driver_running(), "")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_stop()
        self.assertIn("No driver is running here", out.getvalue())

    def test_stop_lets_the_driver_kill_its_trial(self):
        """SIGTERM unwinds the driver like Ctrl-C, so its trial (in its
        own session) is killed with it."""
        code = ("import os, signal, subprocess, sys, time; sys.argv=['x'];"
                " sys.path.insert(0, %r); import loop; loop.ROOT=loop.Path(%r);"
                " signal.signal(signal.SIGTERM, loop._terminated);"
                " loop.hold_driver_lock();"
                " t = subprocess.Popen(['sleep', '120'], start_new_session=True)\n"
                "try:\n print(t.pid, flush=True); time.sleep(120)\n"
                "finally:\n os.killpg(t.pid, signal.SIGTERM)"
                % (str(HERE), str(self.tmp)))
        proc = subprocess.Popen([sys.executable, "-c", code], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        trial = int(proc.stdout.readline())
        loop.time = FAST_REAL_TIME
        with contextlib.redirect_stdout(io.StringIO()):
            loop.phase_stop()
        proc.wait(timeout=10)
        for _ in range(50):
            alive = subprocess.run(["ps", "-o", "stat=", "-p", str(trial)],
                                   text=True,
                                   capture_output=True).stdout.strip()
            if alive == "" or alive.startswith("Z"):
                break
            time.sleep(0.1)
        self.assertTrue(alive == "" or alive.startswith("Z"), alive)

    def test_a_refused_command_names_itself(self):
        self.assertEqual(loop.DIE_HEAD, "LOOP NOT STARTED")   # start's own
        self.write_goal()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                self.run_cmd("signoff")
        self.assertIn("!! loop.py signoff: REFUSED", err.getvalue())
        self.assertNotIn("LOOP NOT STARTED", err.getvalue())


class TestSeed(DriverCase):
    """seed_goal_files(): the worktree gets the user's Goal.md, .env and
    venv, and its own copies are never replaced on a resume."""

    def dirs(self):
        primary, wt = self.tmp / "primary", self.tmp / "wt"
        primary.mkdir(), wt.mkdir()
        return primary, wt

    def seed(self, primary, wt):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.seed_goal_files(primary, wt)
        return out.getvalue()

    def test_the_goal(self):
        primary, wt = self.dirs()
        self.assertEqual(self.seed(primary, wt), "")
        self.assertEqual(sorted(p.name for p in wt.iterdir()), [])
        (primary / "Goal.md").write_text("reviewed")
        (wt / "Goal.md").write_text("committed, never reviewed")
        self.seed(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), "reviewed")
        self.assertEqual(self.seed(primary, wt), "")   # identical: silent
        (wt / "Goal.md").write_text("raised to 18")
        (wt / "goal-state.json").write_text("{}")      # a resume
        self.assertIn("WINS", self.seed(primary, wt))
        self.assertEqual((wt / "Goal.md").read_text(), "raised to 18")

    def test_the_design_the_user_last_edited(self):
        primary, wt = self.dirs()
        (primary / "Design.md").write_text("edited after the commit")
        (wt / "Design.md").write_text("as committed")
        self.seed(primary, wt)
        self.assertEqual((wt / "Design.md").read_text(),
                         "edited after the commit")
        (wt / "goal-state.json").write_text("{}")      # a resume
        (primary / "Design.md").write_text("edited in the wrong tree")
        note = self.seed(primary, wt)
        self.assertIn("WINS", note)
        self.assertNotIn("budgets", note)

    def test_steps_queued_before_start_go_with_the_goal(self):
        primary, wt = self.dirs()
        (primary / "next.jsonl").write_text('{"text": "first this"}\n')
        self.assertIn("queued next step", self.seed(primary, wt))
        self.assertFalse((primary / "next.jsonl").exists())
        self.assertIn("first this", (wt / "next.jsonl").read_text())

    def test_env_is_copied_and_the_venv_is_linked(self):
        primary, wt = self.dirs()
        (primary / ".env").write_text("KEY=secret\n")
        (primary / ".venv" / "bin").mkdir(parents=True)
        self.seed(primary, wt)
        self.assertEqual((wt / ".env").read_text(), "KEY=secret\n")
        self.assertFalse((wt / ".env").is_symlink())
        self.assertTrue((wt / ".venv").is_symlink())
        self.assertTrue((wt / ".venv" / "bin").is_dir())
        primary2, wt2 = primary / "p", wt / "w"
        primary2.mkdir(), wt2.mkdir()
        (primary2 / ".env").write_text("KEY=primary\n")
        (primary2 / "venv").mkdir()
        (wt2 / ".env").write_text("KEY=mine\n")
        (wt2 / "venv").mkdir()
        self.seed(primary2, wt2)
        self.assertEqual((wt2 / ".env").read_text(), "KEY=mine\n")
        self.assertFalse((wt2 / "venv").is_symlink())


class TestMachinery(DriverCase):
    """machinery(): every part present, the hook wired to block and
    actually denying, other CLIs wired, cdd.json valid."""

    def refused(self):
        return self.dies(loop.machinery)

    def test_a_complete_install_passes_and_logs_no_denial(self):
        loop.machinery()
        self.assertIn("machinery_ok", [e["event"] for e in self.events()])
        self.assertFalse((self.tmp / "logs" / "denials.log").exists())

    def test_a_broken_install_is_refused(self):
        (self.tmp / ".claude" / "agents" / "cdd-strategist.md").unlink()
        self.refused()
        install_machinery(self.tmp, wired=False)
        self.refused()

    def test_the_hook_must_block_on_failure_and_deny(self):
        shipped = json.loads((HERE.parent / "settings.json").read_text())
        hooks = [h for grp in shipped["hooks"]["PreToolUse"]
                 for h in grp["hooks"]]
        self.assertTrue(hooks)
        for h in hooks:
            self.assertEqual(h.get("onFailure"), "block", h)
        s = json.loads(loop.SETTINGS.read_text())
        for grp in s["hooks"]["PreToolUse"]:
            for h in grp["hooks"]:
                h.pop("onFailure", None)
        loop.SETTINGS.write_text(json.dumps(s))
        self.assertIn("onFailure", self.refused())
        install_machinery(self.tmp)
        hook = self.tmp / ".claude" / "hooks" / "enforce_authority.py"
        for body in ("import sys\nsys.exit(0)\n",
                     "raise RuntimeError('boom')\n"):
            hook.write_text(body)
            self.assertIn("did not deny", self.refused())

    def test_other_clis_are_wired(self):
        self.addCleanup(setattr, loop, "require_backend",
                        loop.require_backend)
        loop.require_backend = lambda b: None
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        self.refused()
        self.wire("cursor", loop.HOOK_WIRING["cursor"][1])
        loop.machinery()
        for via in ("", "cursor", "agy"):
            self.assertEqual(loop.hook_selftest(via), "", via)

    def wire(self, backend, content):
        rel = loop.HOOK_WIRING[backend][0]
        (self.tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / rel).write_text(content if isinstance(content, str)
                                    else json.dumps(content))

    def test_wiring_problems(self):
        for b in ("cursor", "agy"):
            self.assertIn("missing", loop.wiring_problem(b))
            self.wire(b, "{oops")
            self.assertIn("does not parse", loop.wiring_problem(b))
            self.wire(b, loop.HOOK_WIRING[b][1])
            self.assertEqual(loop.wiring_problem(b), "")
        spec = json.loads(json.dumps(loop.HOOK_WIRING["cursor"][1]))
        del spec["hooks"]["preToolUse"][0]["failClosed"]
        self.wire("cursor", spec)
        self.assertIn("failClosed", loop.wiring_problem("cursor"))
        spec = json.loads(json.dumps(loop.HOOK_WIRING["agy"][1]))
        spec["cdd-authority"]["enabled"] = False
        self.wire("agy", spec)
        self.assertIn("no enabled", loop.wiring_problem("agy"))

    def test_a_broken_project_config_is_refused(self):
        for bad in ("{not json", {"timezone": "Mars/Olympus"},
                    {"timzone": "UTC"}, {"budgets": {"max_usd": "ten"}},
                    {"models": {"planner": "opus"}},
                    {"gate_remind_hours": 0}):
            (self.tmp / ".claude" / "cdd.json").write_text(
                bad if isinstance(bad, str) else json.dumps(bad))
            self.write_goal()
            with self.subTest(bad=bad):
                self.refused()


class TestProjectConfig(DriverCase):
    """`.claude/cdd.json`: the project's clock and defaults."""

    def test_no_file_means_the_system_clock(self):
        want = datetime.now().astimezone().utcoffset()
        self.assertEqual(datetime.fromisoformat(loop.now()).utcoffset(), want)

    def test_the_hook_logs_on_the_same_clock(self):
        (self.tmp / ".claude" / "cdd.json").write_text(
            json.dumps({"timezone": "Asia/Kolkata"}))
        hook_verdict("generator", "Write",
                     {"file_path": str(self.tmp / "goal.json")}, "src/",
                     str(self.tmp))
        line = (self.tmp / "logs" / "denials.log").read_text()
        self.assertRegex(line.split("\t")[0], r"\+05:30$")

    def test_models_and_effort_fall_back_to_it_before_the_builtins(self):
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(
            {"models": {"evaluator_audit": "claude-sonnet-5-5"},
             "effort": {"generator": "high"}}))
        cfg = self.write_goal()
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator_audit", "claude-sonnet-5-5", "high"))
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "high")
        cfg["effort"] = {"generator": "low"}          # the goal wins
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "low")


class TestInit(DriverCase):
    """`loop.py init`: writes cdd.json by flag or interview, never drops a
    key, wires each CLI, names one that is not ready."""

    def setUp(self):
        super().setUp()
        for n in ("cli_problem", "backend_problem", "asks_allowed", "ask"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
        self.real_asks_allowed = loop.asks_allowed
        loop.cli_problem = lambda: ""
        loop.backend_problem = lambda b: ""
        loop.asks_allowed = lambda argv: False
        self.asked = []

    def init(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop.phase_init(["init", *args])
        return out.getvalue()

    def answers(self, table):
        """Answer `init`'s questions from {prefix: [answers...]}; anything
        else gets Enter."""
        loop.asks_allowed = lambda argv: "--yes" not in argv

        def ask(q, default=""):
            self.asked.append(q)
            for prefix, queue in table.items():
                if q.startswith(prefix) and queue:
                    got = queue.pop(0)
                    return "" if got == "-" else (got or default)
            return default
        loop.ask = ask

    def cdd(self, obj):
        (self.tmp / ".claude" / "cdd.json").write_text(json.dumps(obj))

    def test_a_flag_updates_its_key_and_force_never_drops_the_rest(self):
        self.init("--timezone", "Europe/Berlin")
        self.assertEqual(loop.project_cfg(), {"timezone": "Europe/Berlin"})
        self.cdd({"timezone": "Europe/Berlin",
                  "models": {"evaluator": "claude-sonnet-5-5"},
                  "budgets": {"max_iterations": 30}})
        self.init()                                 # no flag: zone kept
        self.assertEqual(loop.project_cfg()["timezone"], "Europe/Berlin")
        self.init("--timezone", "UTC", "--force")
        self.assertEqual(loop.project_cfg(), {
            "timezone": "UTC", "models": {"evaluator": "claude-sonnet-5-5"},
            "budgets": {"max_iterations": 30}})
        self.assertIn("unchanged", self.init("--timezone", "UTC"))
        (self.tmp / ".claude" / "cdd.json").write_text("{oops")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.init()                             # needs --force
        self.init("--force", "--timezone", "UTC")
        self.assertEqual(loop.project_cfg(), {"timezone": "UTC"})

    def test_the_interview_writes_only_what_differs_from_the_builtins(self):
        self.answers({"time zone": ["Asia/Taipei"], "CLIs": ["claude"],
                      "evaluator model": ["cursor:grok-4.7-high"],
                      "evaluator_audit model": ["agy:gemini-4-hydrogen-high"],
                      "generator effort": ["high"],
                      "planner effort": ["high"],          # = built-in
                      "max_iterations": ["25"]})
        out = self.init()
        self.assertEqual(loop.project_cfg(), {
            "timezone": "Asia/Taipei",
            "models": {"evaluator": "cursor:grok-4.7-high",
                       "evaluator_audit": "agy:gemini-4-hydrogen-high"},
            "effort": {"generator": "high"},
            "budgets": {"max_iterations": 25}})
        self.assertEqual(loop.project_cfg_problems(), [])
        for b in ("cursor", "agy"):                 # added and wired
            self.assertEqual(loop.wiring_problem(b), "", b)
        self.assertNotIn("evaluator effort", " ".join(self.asked))
        self.assertIn("agy: ok", out)

    def test_bad_answers_are_asked_again_and_dash_clears(self):
        self.cdd({"models": {"planner": "claude-sonnet-5-5"}})
        self.answers({"time zone": ["Mars/Olympus", "UTC"],
                      "CLIs": ["copilot", "claude"],
                      "planner model": ["-"],
                      "generator model": ["opus", "claude-opus-5-5"],
                      "strategist effort": ["huge", "medium"],
                      "max_wall_hours": ["soon", "12"]})
        self.init()
        self.assertEqual(loop.project_cfg(), {
            "timezone": "UTC", "models": {"generator": "claude-opus-5-5"},
            "effort": {"strategist": "medium"},
            "budgets": {"max_wall_hours": 12}})

    def test_an_unmetered_role_says_max_iterations_is_needed(self):
        self.answers({"evaluator model": ["agy:gemini-4-hydrogen-high"],
                      "max_iterations": ["many", ""]})
        out = self.init()
        self.assertNotIn("budgets", loop.project_cfg())
        self.assertIn("every Experiment.md must set it", out)
        q = [q for q in self.asked if q.startswith("max_iterations")]
        self.assertEqual(len(q), 2)
        self.assertIn("agy report no cost", q[0])

    def test_a_cli_that_is_not_ready_is_named_and_exits_1(self):
        loop.backend_problem = lambda b: (
            "A role runs on agy, and `agy` is not on PATH." if b == "agy"
            else "")
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, \
                contextlib.redirect_stdout(out):
            loop.phase_init(["init", "--yes", "--tools", "claude,agy"])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("agy: NOT READY", out.getvalue())
        self.assertIn("claude: ok", out.getvalue())
        self.assertEqual(loop.wiring_problem("agy"), "")   # still written
        self.assertIn("max_iterations", out.getvalue())     # the note

    def test_init_wires_each_cli_and_points_agents_md_at_claude_md(self):
        loop.asks_allowed = self.real_asks_allowed     # --yes: no stdin
        (self.tmp / "AGENTS.md").write_text("# Ours\n")
        for _ in range(2):
            self.init("--yes", "--tools", "claude,cursor,agy")
        for b in ("cursor", "agy"):
            self.assertEqual(loop.wiring_problem(b), "", b)
        text = (self.tmp / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# Ours"))
        self.assertEqual(text.count("CLAUDE.md"), 1)


class TestStatus(DriverCase):
    """`loop.py status`: where it is, whether it is alive, what it has
    spent, and a reason a human must act on in full."""

    def test_an_empty_or_sparse_tree(self):
        self.assertIn("Nothing has run", status({}))
        loop.save(loop.STATE, {"phase": "plan"})
        out = status({})
        self.assertIn("phase     plan", out)
        self.assertNotIn("WAITING FOR YOU", out)

    def test_progress_criteria_and_budgets(self):
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN.replace(
            "### Phase 1, Step 1:", "### Phase 1, Step 1 [x]:"))
        self.results({"metrics": {"acc": 0.5}})
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 3,
                               "replans": 0, "spent_usd": 4.0,
                               "gpu_hours": 0.0,
                               "current_ticket": "Phase 1, Step 2",
                               "started_epoch": loop.time.time(),
                               "started": "2026-07-30T00:00:00+00:00"})
        out = status(cfg)
        for s in ("1/2 done", "[x] Phase 1, Step 1", "[ ] Phase 1, Step 2",
                  "ok   acc", "3 / 8", "$4.00 / $10.00"):
            self.assertIn(s, out)

    def test_an_escalation_is_whole_a_routine_line_is_not(self):
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 1,
                               "started_epoch": loop.time.time()})
        loop.event("escalate", detail="generator stopped: " + "x" * 300
                   + " END")
        loop.event("criterion", detail="ok   " + "y" * 300)
        out = status({})
        self.assertIn("END", out)
        self.assertIn("generator stopped", out)
        self.assertNotIn("y" * 100, out)

    def test_a_dead_or_live_driver(self):
        cfg = self.write_goal()
        loop.save(loop.STATE, {"phase": "contract_review"})
        self.assertIn("not running", status(cfg))
        loop.hold_driver_lock()                       # the driver is up
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("loop_start", detail="x")
        out = status(cfg)
        self.assertIn(f"running (pid {os.getpid()} since", out)
        self.assertIn("last event 0m ago", out)

    def test_a_stop_report_is_cut_at_a_word_boundary(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        for report, said_starts, said_has in (
                (("prologue " * 80) + "boundary denial explained. "
                 "STATUS: stopped", "prologue", "boundary denial explained"),
                ("needs a decision. STATUS: stopped", "needs a decision.",
                 "needs a decision.")):
            loop.EVENTS.unlink(missing_ok=True)
            loop.claude = lambda *a, r=report, **k: r
            loop.phase_iterate(self.write_goal(), self.iterate_state())
            esc = [e for e in self.events() if e["event"] == "escalate"][0]
            said = esc["detail"].split("generator stopped: ", 1)[1]
            self.assertTrue(said.startswith(said_starts), said[:30])
            self.assertIn(said_has, said)

    def test_the_planner_reports_its_tickets(self):
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: (
            (self.tmp / "Plan.md").write_text(PLAN) or "")
        loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertEqual(planned[0]["detail"], "2 tickets")
        (self.tmp / "Plan.md").unlink()
        loop.claude = lambda *a, **k: ""
        with self.assertRaises(SystemExit):
            loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertIn("NO Plan.md", planned[-1]["detail"])

    def test_the_approval_event_names_its_gate(self):
        loop.auto_gate({"contract": "OK after 0 revision(s)"}, "plan")
        approved = [e for e in self.events() if e["event"] == "approved"]
        self.assertEqual(len(approved), 1)
        self.assertIn("plan", approved[0].get("detail", ""))


class TestFindLoop(DriverCase):
    """status/approve typed in the primary tree find the worktree's loop."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A && git commit -q -m base")
        self.wt = self.tmp.parent / (self.tmp.name + "-loop")
        self.addCleanup(shutil.rmtree, self.wt, ignore_errors=True)

    def test_it_finds_the_tree_holding_the_state(self):
        loop.sh(f"git worktree add -q {self.wt} -b loop/x")
        self.assertEqual(loop.find_loop(), self.tmp)     # none anywhere
        (self.wt / "loop-state.json").write_text('{"phase": "gate"}')
        self.assertEqual(loop.find_loop(), self.wt)
        loop.save(loop.STATE, {"phase": "iterate"})
        self.assertEqual(loop.find_loop(), self.tmp)     # here wins

    def test_rebind_moves_every_path(self):
        loop.rebind(self.wt)
        self.addCleanup(use_root, self.tmp)
        self.assertEqual(loop.STATE, self.wt / "loop-state.json")
        self.assertEqual(loop.APPROVALS, self.wt / "approvals")
        self.assertEqual(loop.GOAL_MD, self.wt / "Goal.md")
        self.assertEqual(loop.FINDINGS, self.wt / "Findings.md")


class TestGitignore(DriverCase):
    """The driver's own files never enter a commit."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q . && git config user.name t && "
                "git config user.email t@t")

    def test_entries_are_anchored_kept_and_never_duplicated(self):
        loop.ensure_gitignore()
        body = (self.tmp / ".gitignore").read_text()
        for p in loop.DRIVER_IGNORED:
            self.assertIn(p, body)
        loop.ensure_gitignore()
        self.assertEqual(body, (self.tmp / ".gitignore").read_text())
        (self.tmp / ".gitignore").write_text("logs/\nevents.jsonl\n")
        loop.ensure_gitignore()
        lines = (self.tmp / ".gitignore").read_text().splitlines()
        self.assertIn("logs/", lines)
        self.assertEqual(lines.count("/events.jsonl"), 1)
        self.assertNotIn("events.jsonl", lines)        # rewritten
        self.assertIn("/loop-state.json", lines)

    def test_a_feature_commit_carries_no_loop_bookkeeping(self):
        loop.ensure_gitignore()
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("iteration", detail="Phase 1, Step 2")
        trace = self.tmp / "journal" / "traces" / "s.jsonl"
        trace.parent.mkdir(parents=True)
        trace.write_text('{"raw": "transcript"}\n')
        real = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, real, True)
        (self.tmp / ".venv").symlink_to(real, target_is_directory=True)
        src = self.tmp / "src" / "cli.py"
        src.parent.mkdir(parents=True)
        src.write_text("print('hi')\n")
        self.assertTrue(loop.git_commit("feat(loop): Phase 1, Step 2"))
        staged = loop.sh("git show --stat --name-only HEAD").stdout
        self.assertIn("src/cli.py", staged)
        for p in ("events.jsonl", "loop-state.json", "journal/traces",
                  ".venv"):
            self.assertNotIn(p, staged)


class TestJournal(DriverCase):
    """write_journal(): the experiment's record, written on every exit,
    with what a retro needs."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def state(self, **over):
        st = {"phase": "done", "iteration": 3, "replans": 1,
              "spent_usd": 32.85, "started": "2026-07-31T10:22:18+00:00",
              "started_epoch": loop.time.time()}
        st.update(over)
        return st

    def record(self, cfg=None, **over):
        return loop.write_journal(cfg or self.write_goal(),
                                  self.state(**over)).read_text()

    def test_the_record_names_the_loop_and_its_numbers(self):
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 1, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "PASS", "reason": "clean",
             "evidence": [], "criteria": []}) + "\n")
        cfg = self.write_goal(type="build", goal="prove the pipeline")
        p = loop.write_journal(cfg, self.state())
        self.assertEqual(p.name, "20260731-102218-build.md")
        for needle in ("prove the pipeline", "32.85", "Phase 1, Step 1",
                       "## Feedback", "## Criteria"):
            self.assertIn(needle, p.read_text())

    def test_human_latency_is_calendar_minus_runtime(self):
        loop.event("escalate", detail="forged evidence at Step 7")
        text = self.record(phase="iterate", run_hours=0.5,
                           started_epoch=loop.time.time() - 4 * 3600)
        self.assertIn("forged evidence at Step 7", text)
        self.assertIn("driver runtime: 0.5h", text)
        self.assertRegex(text, r"elapsed: 4\.0h calendar — 3\.5h")

    def test_the_notable_events_reach_the_record(self):
        loop.event("hook_denials", detail="evaluator: 3 authority denial(s)")
        loop.event("note", detail="swapped SIM_MODEL by hand", by="user")
        loop.event("stop_adjudicated", detail="Phase 1, Step 1: REPLAN")
        loop.event("monitor_overruled", detail="INTERVENE on old noise")
        loop.event("approval_waiting", gate="plan",
                   detail="plan gate open 4.0h; approve when ready")
        for _ in range(5):
            loop.event("session_died", detail="generator: EAI_AGAIN")
        loop.event("escalate", detail="no usable verdict")
        loop.event("session_died", detail="evaluator: 529")
        text = self.record()
        for needle in ("hook_denials", "3 authority denial",
                       "swapped SIM_MODEL", "stop_adjudicated",
                       "monitor_overruled", "**approval_waiting**",
                       "Only the `## Feedback` block survives",
                       "×5 **session_died** — generator: EAI_AGAIN",
                       "**escalate** — no usable verdict"):
            self.assertIn(needle, text)
        # a streak of deaths is one line, flushed before the escalation
        self.assertEqual(text.count("**session_died**"), 2)
        self.assertLess(text.index("×5"), text.index("**escalate**"))

    def test_a_replan_reason_is_not_cut_mid_sentence(self):
        reason = "plan defect: " + "the Spec contradicts Goal.md " * 12
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 2, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "REPLAN", "reason": reason,
             "evidence": [], "criteria": []}) + "\n")
        self.assertIn(reason, self.record())

    def test_the_driver_writes_one_even_when_a_phase_dies(self):
        self.write_goal(type="build")
        loop.save(loop.GSTATE, {
            "kind": "goal", "goal": "test goal", "phase": "experiment",
            "started": loop.now(), "started_epoch": loop.time.time(),
            "run_hours": 0.0, "run_epoch": None, "spent_usd": 0.0,
            "gpu_hours": 0.0, "declarations": [], "caps": {},
            "findings_at_start": "",
            "experiments": [{"n": 1, "title": "test goal", "answers": "U1",
                             "why": "", "outcome": "running",
                             "started": loop.now()}]})
        loop.claude = lambda *a, **k: ""
        self.addCleanup(setattr, loop, "phase_plan", loop.phase_plan)
        loop.phase_plan = lambda *a, **k: sys.exit(1)
        with self.assertRaises(SystemExit):
            self.run_cmd("--here")
        self.assertTrue(list((self.tmp / "journal").glob("*-build.md")),
                        "a driver that died left no record at all")

    def test_denials_are_counted_as_records_and_quoted(self):
        log = self.tmp / "logs" / "denials.log"
        log.write_text(           # an older hook's multiline record
            "2026-09-01T10:00:00\tgenerator\tmsg\tBash: echo a\necho b\n"
            "2026-09-01T10:00:05\tevaluator\tmsg\tBash: x\n")
        self.assertEqual(loop.denials_seen(), 2)
        log.unlink()
        self.write_goal()
        real = loop.subprocess

        def run(cmd, **k):
            with log.open("a") as fh:          # the hook, mid-session
                fh.write("2026-10-15T10:01:00+08:00\tgenerator\t"
                         "Core files are read-only to the Generator.\t"
                         "Bash: echo x > Plan.md\tnet=target "
                         "token=plan.md\tfull=-\n")
            return types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.1, "result": "r"}),
                returncode=0, stderr="")
        loop.subprocess = types.SimpleNamespace(
            run=run, Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(setattr, loop, "subprocess", real)
        loop.claude({}, "generator", "p")
        den = [e for e in self.events() if e["event"] == "hook_denials"]
        self.assertEqual(len(den), 1)
        for s in ("1 authority denial", "Core files are read-only",
                  "echo x > Plan.md", "net=target token=plan.md"):
            self.assertIn(s, den[0]["detail"])

    def test_a_note_is_an_event_the_record_shows(self):
        def note(*extra):
            return subprocess.run(
                [sys.executable, str(HERE / "loop.py"), "note", *extra],
                env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.tmp)},
                capture_output=True, text=True)
        loop.save(loop.STATE, {"phase": "iterate"})
        r = note()
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)
        self.assertEqual(self.events(), [])
        r = note("deleted iterations 1-4 checkpoints to free disk")
        self.assertEqual(r.returncode, 0, r.stderr)
        ev = [e for e in self.events() if e["event"] == "note"]
        self.assertEqual(len(ev), 1)
        self.assertIn("checkpoints", ev[0]["detail"])
        self.assertEqual(ev[0].get("by"), "user")


class TestManifest(DriverCase):
    """The release's manifest, and a tree that drifted from it."""

    def setUp(self):
        super().setUp()
        (self.tmp / "CLAUDE.md").write_text(
            "# Concept-Driven Development (CDD) 8.1.20\n")
        (self.tmp / "skills").mkdir(exist_ok=True)
        (self.tmp / "skills" / "x.md").write_text("skill\n")
        (self.tmp / ".claude" / "settings.local.json").write_text("{}")
        (self.tmp / ".claude" / "driver").mkdir(parents=True, exist_ok=True)
        (self.tmp / ".claude" / "driver" / "toy_project.sh").write_text("")

    def test_a_pristine_tree_reports_the_release(self):
        self.assertIsNone(loop.template_drift())
        self.assertEqual(loop.framework_label(), "8.1.20 (no manifest)")
        loop.write_manifest()
        self.assertEqual(loop.framework_label(), "8.1.20")
        self.assertEqual(loop.template_drift(), ("8.1.20", []))
        files = json.loads(loop.MANIFEST.read_text())["files"]
        self.assertIn("CLAUDE.md", files)
        self.assertIn("skills/x.md", files)
        for skip in (".claude/settings.json", ".claude/settings.local.json",
                     ".claude/driver/manifest.json",
                     ".claude/driver/toy_project.sh"):     # a toy drops it
            self.assertNotIn(skip, files)
        loop.machinery()
        self.assertNotIn("template_drift", [e["event"] for e in self.events()])
        (self.tmp / "Plan.md").write_text(PLAN)
        text = loop.write_journal(self.write_goal(), {
            "phase": "done", "iteration": 1, "replans": 0,
            "spent_usd": 0.0, "started": "2026-10-15T10:00:00+08:00",
            "started_epoch": loop.time.time()}).read_text()
        self.assertIn("- framework: 8.1.20", text)

    def test_a_hot_patched_tree_names_the_file(self):
        loop.write_manifest()
        hook = self.tmp / ".claude" / "hooks" / "enforce_authority.py"
        hook.write_text(hook.read_text() + "# local fix\n")
        (self.tmp / "skills" / "x.md").unlink()           # missing too
        _version, changed = loop.template_drift()
        self.assertEqual(changed, [".claude/hooks/enforce_authority.py",
                                   "skills/x.md"])
        self.assertEqual(loop.framework_label(),
                         "8.1.20+local(2: enforce_authority.py, x.md)")
        loop.machinery()
        drift = [e for e in self.events() if e["event"] == "template_drift"]
        self.assertEqual(len(drift), 1)
        self.assertIn("format-patch", drift[0]["detail"])

    def test_an_untracked_file_is_not_in_the_manifest(self):
        loop.sh("git init -q . && git config user.email t@t && "
                "git config user.name t")
        loop.sh("git add CLAUDE.md .claude && git commit -qm x")
        (self.tmp / ".claude" / "scheduled_tasks.lock").write_text("{}")
        m = loop.load(loop.write_manifest(), {})
        self.assertIn(".claude/hooks/enforce_authority.py", m["files"])
        self.assertNotIn(".claude/scheduled_tasks.lock", m["files"])


class TestHelpAndOptions(DriverCase):
    """preview.14 (retro-20261210 9.4): `--help` is help, and an option
    nobody reads is refused instead of dropped."""

    def test_help_prints_the_commands_and_does_nothing(self):
        for args in (("--help",), ("-h",), ("init", "--help"),
                     ("pair", "end", "--help")):
            out = self.run_cmd(*args)
            self.assertIn("pair run [--stall-min=N] -- <command>", out)
            self.assertIn("init [--yes]", out)
        self.assertFalse((self.tmp / ".claude" / "cdd.json").exists())
        self.assertEqual(self.events(), [])

    def test_an_unknown_option_is_refused(self):
        err = self.dies(self.run_cmd, "status", "--jsno")
        self.assertIn("loop.py: REFUSED", err)
        self.assertIn("unknown option --jsno", err)
        self.assertIn("unknown option -x",
                      self.dies(self.run_cmd, "note", "-x was changed"))
        # every option some command reads is known
        for flag in ("--here", "--no-push", "--yes", "--force", "--new",
                     "--clear", "--json", "--no-audit", "--change", "--run",
                     "--usd", "--accept", "--source", "--timezone",
                     "--tools", "--stall-min", "--min", "--language",
                     "--forbid-read", "--forbid-write", "--forbid-text"):
            self.assertIn(flag, loop.FLAGS)


class TestInitHoldsTheProject(TestInit):
    """preview.14: `init` writes the driver's .gitignore lines, the
    language the owner reads and what no agent may touch."""

    def test_the_drivers_lines_are_in_gitignore_from_the_first_commit(self):
        self.init("--yes")                            # not a repository
        self.assertFalse((self.tmp / ".gitignore").exists())
        loop.sh("git init -q .")
        out = self.init("--yes")
        lines = (self.tmp / ".gitignore").read_text().splitlines()
        for want in ("/events.jsonl", "__pycache__/", "journal/traces/",
                     "/pair-state.json"):
            self.assertIn(want, lines)
        self.assertIn(".gitignore", out)
        self.assertNotIn(".gitignore", self.init("--yes"))   # once

    def test_the_forbid_lists_and_the_language_are_set_by_flag(self):
        out = self.init("--yes", "--forbid-read", "data, private",
                        "--forbid-text", "curl ,api.openai.com",
                        "--language", "Traditional Chinese (Taiwan)")
        cfg = loop.project_cfg()
        self.assertEqual(cfg["forbid_read"], ["data", "private"])
        self.assertEqual(cfg["forbid_text"], ["curl ", "api.openai.com"])
        self.assertEqual(cfg["language"], "Traditional Chinese (Taiwan)")
        self.assertNotIn("forbid_write", cfg)
        self.assertIn("tried on the hook, and held in every session", out)
        self.assertIn("forbid_read `data` names nothing here now", out)
        self.assertEqual(loop.project_cfg_problems(), [])
        self.assertEqual(hook_verdict(
            None, "Read", {"file_path": str(self.tmp / "data" / "a")},
            None, str(self.tmp)), "deny")
        # a flag sets its whole key; "-" clears it; the rest is kept
        self.init("--yes", "--forbid-read", "-", "--language", "-")
        cfg = loop.project_cfg()
        self.assertNotIn("forbid_read", cfg)
        self.assertNotIn("language", cfg)
        self.assertEqual(cfg["forbid_text"], ["curl ", "api.openai.com"])

    def test_what_is_said_to_hold_was_tried(self):
        """preview.15 (retro-20261217 7.3): `init` printed "held by the
        hook" over an absolute entry that held nothing."""
        (self.tmp / "data").mkdir()
        (self.tmp / "data" / "a").write_text("x")
        out = self.init("--yes", "--forbid-read", f"{self.tmp}/data")
        self.assertIn("tried on the hook, and held", out)
        self.assertNotIn("names nothing", out)
        self.assertEqual(hook_verdict(None, "Bash", {"command":
                                                     "cat data/a"},
                                      None, str(self.tmp)), "deny")
        loop.machinery()                                 # `start` agrees
        buf = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(buf):
            loop.phase_init(["init", "--yes", "--forbid-read", "data,."])
        self.assertIn("forbid_read `.` is the whole project",
                      buf.getvalue())
        self.assertIn("forbid_read `.` is the whole project",
                      self.dies(loop.machinery))
        # an entry the hook cannot hold, however it came about
        self.cdd({"forbid_read": ["data"], "forbid_write": ["data"]})
        self.addCleanup(setattr, loop.hook_module(), "entry_named",
                        loop.hook_module().entry_named)
        loop.hook_module().entry_named = lambda t, entries: ""
        self.assertEqual(loop.forbid_tried()[0],
                         ["forbid_read `data` holds nothing",
                          "forbid_write `data` holds nothing"])

    def test_the_interview_asks_for_them(self):
        self.answers({"language you read": ["Deutsch"],
                      "forbid_read": ["data,private"],
                      "forbid_write": ["-"]})
        self.cdd({"forbid_write": ["bench"]})
        self.init()
        cfg = loop.project_cfg()
        self.assertEqual((cfg["language"], cfg["forbid_read"]),
                         ("Deutsch", ["data", "private"]))
        self.assertNotIn("forbid_write", cfg)

    def test_a_loop_role_does_not_run_init(self):
        self.addCleanup(os.environ.pop, "CDD_ROLE", None)
        os.environ["CDD_ROLE"] = "generator"
        self.assertIn("`init` is the user's", self.dies(
            self.init, "--yes", "--forbid-read", "-"))

    def test_a_list_read_and_grep_never_reach_is_not_ready(self):
        self.cdd({"forbid_read": ["data"]})
        loop.SETTINGS.write_text(json.dumps({"hooks": {"PreToolUse": [{
            "matcher": "Bash|Write|Edit", "hooks": [{
                "command": "python3 .claude/hooks/enforce_authority.py",
                "onFailure": "block"}]}]}}))
        self.assertIn("Read, Grep never reach the hook",
                      loop.forbid_read_gap())
        with self.assertRaises(SystemExit):
            self.init("--yes")
        self.assertIn("never reach the hook", self.dies(loop.machinery))

    def test_the_file_is_checked(self):
        self.cdd({"forbid_read": "data", "forbid_text": [""],
                  "language": ""})
        bad = " ".join(loop.project_cfg_problems())
        for want in ("forbid_read: a list", "forbid_text: a list",
                     "language: a name"):
            self.assertIn(want, bad)

    def test_the_goal_review_is_told_the_projects_lists(self):
        self.cdd({"forbid_read": ["data"]})
        loop.GOAL_MD.write_text(md_contract(
            "Goal", {"goal": "g", "forbid_read": ["bench", "data"]}))
        self.assertEqual(loop.forbid_list("forbid_read"), ["data", "bench"])
        p = loop.goal_review_prompt(1, [], "")
        self.assertIn('count for C5: {"forbid_read": ["data"]}', p)
