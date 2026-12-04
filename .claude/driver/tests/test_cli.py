"""The driver's commands and records: start, stop, status, init, budgets, the journal, the manifest."""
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
    DriverCase, FAST_REAL_TIME, FakeClock, HERE, HOOK, PLAN,
    install_machinery, loop, md_contract, use_root)


class TestBudgets(DriverCase):

    def test_max_usd_enforced(self):
        """v8.0 metered spent_usd but budget_exceeded never read it."""
        cfg = {"budgets": {"max_usd": 5}}
        self.assertEqual(loop.budget_exceeded({"spent_usd": 4.9}, cfg), "")
        self.assertEqual(loop.budget_exceeded({"spent_usd": 5.0}, cfg),
                         "max_usd")

    def test_gpu_hours_enforced(self):
        cfg = {"budgets": {"max_gpu_hours": 2}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 2.1}, cfg),
                         "max_gpu_hours")

    def test_iterations_and_replans(self):
        self.assertEqual(loop.budget_exceeded(
            {"iteration": 8}, {"budgets": {"max_iterations": 8}}),
            "max_iterations")
        self.assertEqual(loop.budget_exceeded(
            {"replans": 4}, {"budgets": {"max_replans": 3}}),
            "max_replans")


class TestSeedGoalFiles(DriverCase):
    """v8.1.9. `start` re-copied the primary tree's goal.json over the
    worktree's on every resume, and the worktree's is the copy the
    running driver reads. A user-approved budget raise (15 -> 18
    iterations) was silently reverted twice in one loop on 2026-08-02,
    and because a restart itself costs an iteration, each repair round
    paid for the failure it was repairing."""

    def dirs(self):
        primary, wt = self.tmp / "primary", self.tmp / "wt"
        primary.mkdir(), wt.mkdir()
        return primary, wt

    def test_seeds_a_fresh_worktree(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("# Goal")
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), "# Goal")

    def test_never_overwrites_the_loops_own_copy(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text('{"max_usd": 15}')
        (wt / "Goal.md").write_text('{"max_usd": 18}')
        (wt / "goal-state.json").write_text("{}")         # a resume
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), '{"max_usd": 18}')
        self.assertIn("WINS", out.getvalue())

    def test_a_fresh_goal_runs_the_users_copy(self):
        """preview.2, T1': a committed Goal.md won over the reviewed one."""
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("reviewed")
        (wt / "Goal.md").write_text("committed, never reviewed")
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / "Goal.md").read_text(), "reviewed")

    def test_identical_copies_say_nothing(self):
        primary, wt = self.dirs()
        (primary / "Goal.md").write_text("same")
        (wt / "Goal.md").write_text("same")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.seed_goal_files(primary, wt)
        self.assertEqual(out.getvalue(), "")


class TestMachinery(DriverCase):

    def assertDies(self):
        return self.assertRaises(SystemExit)

    def test_missing_agent_aborts(self):
        (self.tmp / ".claude" / "agents" / "cdd-strategist.md").unlink()
        with self.assertDies():
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.machinery()
                finally:
                    sys.stderr = real

    def test_unwired_hook_aborts(self):
        install_machinery(self.tmp, wired=False)
        with self.assertDies():
            with open(os.devnull, "w") as null:
                real, sys.stderr = sys.stderr, null
                try:
                    loop.machinery()
                finally:
                    sys.stderr = real

    def test_complete_install_passes(self):
        loop.machinery()
        self.assertTrue(any(e["event"] == "machinery_ok"
                            for e in self.events()))


class TestHumanFacingOutput(DriverCase):
    """journal/feedback-inbox.md 2026-07-30, items 4 and 5: a message
    that exists to make a human act was formatted as a log line."""

    def test_an_escalation_is_not_truncated_in_status(self):
        long = ("generator stopped: " + "x" * 300 + " END")
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 1,
                               "started_epoch": loop.time.time()})
        loop.event("escalate", detail=long)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status({})
        out = buf.getvalue()
        self.assertIn("END", out, "the reason ends mid-word otherwise")
        self.assertIn("generator stopped", out)

    def test_a_stop_report_is_cut_at_a_word_boundary(self):
        """Printing the detail in full exposed where it was cut: the
        driver stores rep[-400:], which opened mid-word."""
        (self.tmp / "Plan.md").write_text(PLAN)
        report = ("prologue " * 80) + "boundary denial explained. " \
                 "STATUS: stopped"
        loop.claude = lambda *a, **k: report
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        esc = [e for e in self.events() if e["event"] == "escalate"][0]
        said = esc["detail"].split("generator stopped: ", 1)[1]
        self.assertTrue(said.startswith("prologue"),
                        f"starts mid-word: {said[:30]!r}")
        self.assertIn("boundary denial explained", said)

    def test_a_short_report_is_not_clipped_at_all(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.claude = lambda *a, **k: "needs a decision. STATUS: stopped"
        st = self.iterate_state()
        loop.phase_iterate(self.write_goal(), st)
        esc = [e for e in self.events() if e["event"] == "escalate"][0]
        self.assertIn("needs a decision.", esc["detail"])

    def test_routine_events_stay_one_line(self):
        loop.save(loop.STATE, {"phase": "iterate", "iteration": 1,
                               "started_epoch": loop.time.time()})
        loop.event("criterion", detail="ok   " + "y" * 300)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status({})
        self.assertNotIn("y" * 100, buf.getvalue(),
                         "a scannable log line stays truncated")


class TestStart(DriverCase):
    """Stage 0: `loop.py start` replaces six manual steps across two
    terminals. It SPAWNS rather than re-execs -- require_isolation()
    refuses to relocate the process that owns every commit, and that
    judgement stands."""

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

    def test_slug_is_branch_safe(self):
        self.assertEqual(loop.slug({"goal": "Run TMMLU+ & write report"}),
                         "run-tmmlu-write-report")
        self.assertEqual(loop.slug({}), "loop")
        self.assertEqual(loop.slug({"goal": "!!!"}), "loop")

    def test_notify_gap_names_the_missing_push(self):
        self.assertIn("notify.sh", loop.notify_gap())
        loop.NOTIFY.parent.mkdir(parents=True, exist_ok=True)
        loop.NOTIFY.write_text("#")
        self.assertEqual(loop.notify_gap(), "")

    def test_launches_detached_with_the_project_dir_pinned(self):
        """preview.4 (T1): no tmux -- its own session, output appended to
        logs/driver.log, `tail -f` to watch, `loop.py stop` to stop."""
        seen = self.capture_launch()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            loop.phase_start({"goal": "toy goal"}, allow_here=True)
        self.assertEqual(seen["cmd"][1:], [".claude/driver/loop.py",
                                           "--here"])
        self.assertTrue(seen["start_new_session"])
        self.assertEqual(seen["cwd"], str(self.tmp))
        # An inherited CLAUDE_PROJECT_DIR would point the child at the
        # PRIMARY tree, so it is pinned explicitly rather than inferred.
        self.assertEqual(seen["env"]["CLAUDE_PROJECT_DIR"], str(self.tmp))
        self.assertTrue(seen["stdout"].name.endswith("logs/driver.log"))
        self.assertIn("tail -f", out.getvalue())
        self.assertIn("loop.py stop", out.getvalue())
        self.assertNotIn("tmux", out.getvalue())

    def test_preflight_runs_before_anything_is_created(self):
        """`check` failing and `start` succeeding is a contradiction."""
        seen = self.capture_launch()
        cfg = {"goal": "toy goal",
               "preflight": [{"name": "impossible", "run": "exit 1"}]}
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_start(cfg, allow_here=True)
        self.assertNotIn("cmd", seen, "the driver must not be launched")

    def test_a_driver_that_dies_immediately_is_reported(self):
        self.capture_launch(survives=False)
        (self.tmp / "logs").mkdir(exist_ok=True)
        (self.tmp / "logs" / "driver.log").write_text(
            "!! LOOP NOT STARTED\nPreflight failed.\n")
        buf = io.StringIO()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(buf):
                loop.phase_start({"goal": "toy goal"}, allow_here=True)

    def test_refuses_a_target_without_the_machinery(self):
        (self.tmp / ".claude" / "driver" / "loop.py").unlink()
        self.capture_launch()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_start({"goal": "toy goal"}, allow_here=True)

    def test_stop_ends_the_driver_and_its_session(self):
        """preview.4 (T1): `loop.py stop` replaces killing the tmux
        session; a real detached driver stand-in is stopped, and the
        lock is free again for `start` to resume."""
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
        """preview.4 live: a trial runs in its own session; SIGTERM must
        unwind the driver like Ctrl-C so the trial is killed with it."""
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

    # 8.3.3: one driver per tree
    def test_a_second_driver_in_the_same_tree_dies(self):
        loop.hold_driver_lock()
        self.assertRegex(loop.driver_running(), r"^pid \d+ since ")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.hold_driver_lock()
        self.assertIn("already running in this tree", err.getvalue())
        self._drop_driver_locks()
        self.assertEqual(loop.driver_running(), "")
        loop.hold_driver_lock()                 # free again once released

    def test_the_lock_is_released_when_the_driver_process_dies(self):
        code = ("import sys; sys.argv=['x']; sys.path.insert(0, %r); "
                "import loop; loop.ROOT=loop.Path(%r); loop.hold_driver_lock()"
                % (str(HERE), str(self.tmp)))
        r = subprocess.run([sys.executable, "-c", code], text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(loop.driver_running(), "")

    def test_start_refuses_a_tree_whose_driver_is_running(self):
        seen = self.capture_launch()
        loop.hold_driver_lock()
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.phase_start({"goal": "toy goal"}, allow_here=True)
        self.assertIn("already running", err.getvalue())
        self.assertNotIn("cmd", seen, "the driver must not be launched")

    def test_start_refuses_another_goals_unfinished_loop(self):
        seen = self.capture_launch()
        target = self.tmp.parent / f"{self.tmp.name}-loop"
        target.mkdir()
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        (target / "goal-state.json").write_text("{}")
        goal_a = md_contract("Goal", {"goal": "goal A"})
        (target / "Goal.md").write_text(goal_a)
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.phase_start({"goal": "goal B"}, allow_here=False)
        self.assertIn("'goal A'", err.getvalue())
        self.assertNotIn("cmd", seen, "the driver must not be launched")
        self.assertEqual((target / "Goal.md").read_text(), goal_a,
                         "nothing was seeded over it")

    def test_same_goal_or_a_closed_loop_is_not_refused(self):
        target = self.tmp / "wt"
        target.mkdir()
        (target / "Goal.md").write_text(md_contract("Goal",
                                                    {"goal": "goal A"}))
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal B"}),
                         "", "signed off: no goal-state.json")
        (target / "goal-state.json").write_text("{}")
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal A"}),
                         "", "same goal, e.g. budgets edited")
        self.assertEqual(loop.unfinished_other_goal(target,
                                                    {"goal": "goal B"}),
                         "goal A")


class TestStatusView(DriverCase):
    """v8.1 dumped loop-state.json raw, which answers none of the four
    questions a human actually has: where is it, is it stuck, how much
    has it burned, does it need me?"""

    def render(self, cfg):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        return buf.getvalue()

    def test_empty_tree_says_so_instead_of_printing_braces(self):
        self.assertIn("Nothing has run", self.render({}))

    def test_shows_progress_criteria_budgets_and_the_pending_gate(self):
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
        out = self.render(cfg)
        self.assertIn("1/2 done", out)
        self.assertIn("[x] Phase 1, Step 1", out)
        self.assertIn("[ ] Phase 1, Step 2", out)
        self.assertIn("ok   acc", out)
        self.assertIn("3 / 8", out)              # iterations vs cap
        self.assertIn("$4.00 / $10.00", out)     # spend vs cap

    def test_survives_a_state_with_no_plan_and_no_criteria(self):
        loop.save(loop.STATE, {"phase": "plan"})
        out = self.render({})
        self.assertIn("phase     plan", out)
        self.assertNotIn("WAITING FOR YOU", out)


class TestFindLoop(DriverCase):
    """`start` runs in the primary tree, the loop runs in a worktree.
    status/approve typed where you ran start must still find it."""

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        (self.tmp / "a.txt").write_text("1")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")
        self.wt = self.tmp.parent / (self.tmp.name + "-loop")
        self.addCleanup(shutil.rmtree, self.wt, ignore_errors=True)

    def add_worktree(self, with_state=True):
        loop.sh(f"git worktree add -q {self.wt} -b loop/x")
        if with_state:
            (self.wt / "loop-state.json").write_text('{"phase": "gate"}')

    def test_uses_this_tree_when_it_has_the_state(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        self.assertEqual(loop.find_loop(), self.tmp)

    def test_finds_the_loop_in_a_sibling_worktree(self):
        self.add_worktree()
        self.assertEqual(loop.find_loop(), self.wt)

    def test_falls_back_to_here_when_no_loop_exists_anywhere(self):
        self.add_worktree(with_state=False)
        self.assertEqual(loop.find_loop(), self.tmp)

    def test_rebind_moves_every_path(self):
        loop.rebind(self.wt)
        self.addCleanup(use_root, self.tmp)
        self.assertEqual(loop.STATE, self.wt / "loop-state.json")
        self.assertEqual(loop.APPROVALS, self.wt / "approvals")
        self.assertEqual(loop.GOAL_MD, self.wt / "Goal.md")
        self.assertEqual(loop.FINDINGS, self.wt / "Findings.md")


class TestObservability(DriverCase):
    """A silent phase and a dead driver used to render identically."""

    def test_every_session_leaves_a_heartbeat(self):
        self.write_goal()
        real = loop.subprocess
        loop.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(
                stdout=json.dumps({"total_cost_usd": 0.5,
                                   "result": "ok"})),
            Popen=real.Popen, STDOUT=real.STDOUT)
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        loop.claude({}, "planner", "p")
        starts = [e for e in self.events() if e["event"] == "session"]
        self.assertEqual(len(starts), 1)
        self.assertIn("planner", starts[0]["detail"])

    def test_planner_reports_how_many_tickets_it_wrote(self):
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: (
            (self.tmp / "Plan.md").write_text(PLAN) or "")
        loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertEqual(planned[0]["detail"], "2 tickets")

    def test_a_planner_that_wrote_nothing_says_so(self):
        # v8.1.4: it still SAYS so, and now it also stops -- there is
        # nothing downstream that can do anything useful with no plan.
        cfg = self.write_goal()
        loop.claude = lambda *a, **k: ""
        with self.assertRaises(SystemExit):
            loop.phase_plan(cfg, {})
        planned = [e for e in self.events() if e["event"] == "planned"]
        self.assertIn("NO Plan.md", planned[0]["detail"])

    def test_status_reports_a_dead_driver(self):
        cfg = self.write_goal()
        loop.save(loop.STATE, {"phase": "contract_review"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        self.assertIn("not running", buf.getvalue())

    def test_status_reports_a_live_driver_and_its_idle_time(self):
        cfg = self.write_goal()
        loop.hold_driver_lock()                       # the driver is up
        self.addCleanup(self._drop_driver_locks)
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("loop_start", detail="x")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(cfg)
        out = buf.getvalue()
        self.assertIn(f"running (pid {os.getpid()} since", out)
        self.assertIn("last event 0m ago", out)


class TestDriverArtifactsStayOutOfCommits(DriverCase):
    """v8.1.5: every `feat(loop):` commit carried the driver's own
    bookkeeping.

    Toy run 4 (2026-07-30, ~/cdd-toy4-loop): commit adb77cf "feat(loop):
    Phase 1, Step 2 CLI" staged events.jsonl, loop-state.json and two
    journal/traces/*.jsonl alongside src/wordfreq/cli.py. governance.md
    section 5 lists all three as ephemeral and GITIGNORED, but nothing
    ever ensured the entries existed -- run-logging.md section 1 makes
    the Planner ensure `logs/`, and these had no owner at all.
    """

    def setUp(self):
        super().setUp()
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")

    def test_entries_are_created_when_there_is_no_gitignore(self):
        loop.ensure_gitignore()
        body = (self.tmp / ".gitignore").read_text()
        for p in loop.DRIVER_IGNORED:
            self.assertIn(p, body)

    def test_existing_entries_are_kept_and_never_duplicated(self):
        (self.tmp / ".gitignore").write_text("logs/\nevents.jsonl\n")
        loop.ensure_gitignore()
        lines = [l.strip() for l in
                 (self.tmp / ".gitignore").read_text().splitlines()]
        self.assertIn("logs/", lines)
        # 8.2.2: the driver's own two root files are anchored, and a
        # line an earlier driver wrote is rewritten, not duplicated.
        self.assertEqual(lines.count("/events.jsonl"), 1)
        self.assertNotIn("events.jsonl", lines)
        self.assertIn("/loop-state.json", lines)

    def test_it_is_idempotent(self):
        loop.ensure_gitignore()
        first = (self.tmp / ".gitignore").read_text()
        loop.ensure_gitignore()
        self.assertEqual(first, (self.tmp / ".gitignore").read_text())

    def test_a_feature_commit_does_not_carry_loop_bookkeeping(self):
        """The defect as observed, end to end."""
        loop.ensure_gitignore()
        loop.save(loop.STATE, {"phase": "iterate"})
        loop.event("iteration", detail="Phase 1, Step 2")
        trace = self.tmp / "journal" / "traces" / "s.jsonl"
        trace.parent.mkdir(parents=True)
        trace.write_text('{"raw": "transcript"}\n')
        src = self.tmp / "src" / "cli.py"
        src.parent.mkdir(parents=True)
        src.write_text("print('hi')\n")

        self.assertTrue(loop.git_commit("feat(loop): Phase 1, Step 2"))
        staged = loop.sh("git show --stat --name-only HEAD").stdout
        self.assertIn("src/cli.py", staged)
        for p in ("events.jsonl", "loop-state.json", "journal/traces"):
            self.assertNotIn(p, staged)


class TestBudgetHotReload(DriverCase):
    """Problem 8 / habits: cfg was read once at startup, so raising a cap
    meant killing tmux -- and a restart costs an iteration."""

    def test_a_raised_cap_is_picked_up_mid_loop(self):
        cfg = {"budgets": {"max_usd": 25}, "criteria": []}
        self.write_goal(budgets={"max_usd": 50})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 50)
        self.assertTrue(any(e["event"] == "budgets_updated"
                            for e in self.events()))

    def test_the_contract_itself_is_not_reloaded(self):
        """Budgets are the user's dial; criteria are frozen
        (loop-protocol.md section 4)."""
        cfg = {"budgets": {"max_usd": 25},
               "criteria": [{"metric": "acc", "op": ">", "value": 0.9,
                             "source": "results/out.json"}]}
        self.write_goal(budgets={"max_usd": 50},
                        criteria=[{"metric": "acc", "op": ">", "value": 0.0,
                                   "source": "results/out.json"}])
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["criteria"][0]["value"], 0.9)

    def test_a_corrupt_goal_file_keeps_the_caps(self):
        cfg = {"budgets": {"max_usd": 25}}
        loop.EXPERIMENT.write_text("## Contract\n```json\n{not json\n```\n")
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 25)

    def test_an_unchanged_file_is_not_an_event(self):
        cfg = {"budgets": {"max_usd": 50}}
        self.write_goal(budgets={"max_usd": 50})
        loop.reload_budgets(cfg)
        self.assertFalse(any(e["event"] == "budgets_updated"
                             for e in self.events()))


class TestJournalRecord(DriverCase):
    """Problem 6: CLAUDE.md and governance.md both said the driver
    appends a loop record. `grep -n journal loop.py` returned comments
    and one reminder string."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 1, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "PASS", "reason": "clean",
             "evidence": [], "criteria": []}) + "\n")

    def state(self, **over):
        st = {"phase": "done", "iteration": 3, "replans": 1,
              "spent_usd": 32.85, "started": "2026-07-31T10:22:18+00:00",
              "started_epoch": loop.time.time()}
        st.update(over)
        return st

    def test_the_record_names_the_loop_and_its_numbers(self):
        cfg = self.write_goal(type="build", goal="prove the pipeline")
        p = loop.write_journal(cfg, self.state())
        self.assertEqual(p.name, "20260731-102218-build.md")
        text = p.read_text()
        for needle in ("prove the pipeline", "32.85", "Phase 1, Step 1",
                       "## Feedback", "## Criteria"):
            self.assertIn(needle, text)

    def test_the_record_separates_human_latency_from_runtime(self):
        """v8.1.9: "too many human interruptions" was the 2026-08-02
        retro's headline complaint and the record carried no number for
        it -- 0.9h of driver runtime says nothing about the seven times
        a person had to be fetched. calendar - runtime is that number."""
        cfg = self.write_goal()
        loop.event("escalate", detail="needs a human")
        st = self.state(run_hours=0.5,
                        started_epoch=loop.time.time() - 4 * 3600)
        text = loop.write_journal(cfg, st).read_text()
        self.assertIn("driver runtime: 0.5h", text)
        self.assertRegex(text, r"elapsed: 4\.0h calendar — 3\.5h")

    def test_an_escalation_is_recorded_too(self):
        """The loops that most need a record are the ones that do not
        finish -- writing only on `done` would have missed the run this
        whole release comes from."""
        cfg = self.write_goal()
        loop.event("escalate", detail="forged evidence at Step 7")
        p = loop.write_journal(cfg, self.state(phase="iterate"))
        self.assertIn("forged evidence at Step 7", p.read_text())

    def test_the_driver_writes_one_even_when_a_phase_dies(self):
        cfg = self.write_goal(type="build")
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
        argv, sys.argv = sys.argv, ["loop.py", "--here"]
        self.addCleanup(setattr, sys, "argv", argv)

        class Quiet(io.StringIO):
            def reconfigure(self, **_kw):     # main() line-buffers stdout
                pass
        with contextlib.redirect_stdout(Quiet()):
            with self.assertRaises(SystemExit):
                loop.main()
        self.assertTrue(list((self.tmp / "journal").glob("*-build.md")),
                        "a driver that died left no record at all")


class TestRuntimeClock(DriverCase):
    """v8.1.7: max_wall_hours meters DRIVER RUNTIME, not the calendar.

    2026-07-31 toy loop: 3.6h at the plan gate with the driver process
    dead; the approval landed and the next budget check escalated
    `budget exhausted: max_wall_hours` before one ticket ran, $0 spent
    since resume. The gate is pitched as approve-from-your-phone, so an
    overnight approval was guaranteed to escalate on resume.
    """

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
        """The driver was not running; nothing accrued."""
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        st = {"run_hours": 0.4, "run_epoch": None,
              "started_epoch": 1_000_000.0}
        self.assertAlmostEqual(loop.wall_hours(st), 0.4, places=3)
        self.assertEqual(
            loop.budget_exceeded(st, {"budgets": {"max_wall_hours": 2}}),
            "")

    def test_a_crashed_run_is_closed_at_its_last_event(self):
        """A run that died left run_epoch open. Credit it only up to the
        last moment the driver can be PROVEN to have been alive --
        crediting the crash gap would restore the bug."""
        t0 = 1_000_000.0
        loop.EVENTS.write_text("")
        os.utime(loop.EVENTS, (t0 + 1800, t0 + 1800))
        loop.time = FakeClock(start=t0 + 10 * 3600)   # found 10h later
        st = {"run_epoch": t0, "run_hours": 0.0}
        loop.clock_start(st)
        self.assertAlmostEqual(st["run_hours"], 0.5, places=2)

    def test_a_finished_loop_does_not_keep_billing_itself(self):
        """Found by the 8.1.7 shakedown run: the driver exited with
        run_epoch still open, so every later `status` on a loop that had
        already reported `done` billed it for the calendar time since --
        the reading this whole mechanism exists to remove."""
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

    def test_status_separates_calendar_age_from_metered_runtime(self):
        loop.time = FakeClock(start=1_000_000.0 + 30 * 3600)
        loop.save(loop.STATE, {"phase": "gate", "iteration": 1,
                               "started": "2026-07-31T05:04:00+00:00",
                               "started_epoch": 1_000_000.0,
                               "run_hours": 0.4, "run_epoch": None})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loop.phase_status(self.write_goal(
                budgets={"max_iterations": 8, "max_usd": 10,
                         "max_wall_hours": 2}))
        out = buf.getvalue()
        self.assertIn("30.0h ago", out)          # calendar, informational
        self.assertIn("runtime     0.4h / 2.0h", out)   # what is metered

    def test_the_approval_event_names_its_gate(self):
        """It rendered as a bare "approved:" -- the one event confirming
        a gate cleared named nothing. 8.4.0-preview: it clears itself."""
        self.assertTrue(loop.auto_gate({"contract": "OK after 0 "
                                                    "revision(s)"}, "plan"))
        approved = [e for e in self.events() if e["event"] == "approved"]
        self.assertEqual(len(approved), 1)
        self.assertIn("plan", approved[0].get("detail", ""))


class TestDenialsAreCountedAsRecords(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 9: a log written by
    an older hook carries a command's newlines; a record starts with its
    timestamp."""

    def test_an_old_multiline_record_counts_once(self):
        (self.tmp / "logs" / "denials.log").write_text(
            "2026-09-01T10:00:00\tgenerator\tmsg\tBash: echo a\necho b\n"
            "2026-09-01T10:00:05\tevaluator\tmsg\tBash: x\n")
        self.assertEqual(loop.denials_seen(), 2)


class TestGpuCapZeroIsNoCap(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 5: `max_gpu_hours:
    0` escalated the OpenRouter smoke during its contract review."""

    def test_zero_is_not_breached_before_the_first_tick(self):
        cfg = {"budgets": {"max_gpu_hours": 0}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 0.0}, cfg), "")
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 9.0}, cfg), "")

    def test_a_positive_cap_still_trips(self):
        cfg = {"budgets": {"max_gpu_hours": 1}}
        self.assertEqual(loop.budget_exceeded({"gpu_hours": 1.5}, cfg),
                         "max_gpu_hours")


class TestSeedEnvAndVenv(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 7: three loops
    failed their own preflight on the first `start` because the
    worktree had no `.env` and no virtualenv."""

    def dirs(self):
        primary, wt = self.tmp / "primary", self.tmp / "wt"
        primary.mkdir(), wt.mkdir()
        return primary, wt

    def test_env_is_copied_and_the_venv_is_linked(self):
        primary, wt = self.dirs()
        (primary / ".env").write_text("KEY=secret\n")
        (primary / ".venv" / "bin").mkdir(parents=True)
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / ".env").read_text(), "KEY=secret\n")
        self.assertFalse((wt / ".env").is_symlink())
        self.assertTrue((wt / ".venv").is_symlink())
        self.assertTrue((wt / ".venv" / "bin").is_dir())

    def test_the_worktrees_own_copies_are_never_replaced(self):
        primary, wt = self.dirs()
        (primary / ".env").write_text("KEY=primary\n")
        (primary / "venv").mkdir()
        (wt / ".env").write_text("KEY=mine\n")
        (wt / "venv").mkdir()
        loop.seed_goal_files(primary, wt)
        self.assertEqual((wt / ".env").read_text(), "KEY=mine\n")
        self.assertFalse((wt / "venv").is_symlink())

    def test_nothing_to_seed_seeds_nothing(self):
        primary, wt = self.dirs()
        loop.seed_goal_files(primary, wt)
        self.assertEqual(sorted(p.name for p in wt.iterdir()), [])


class TestJournalShowsDenialsAndNotes(DriverCase):
    """journal/from-aibench-retro-20260902.md problem 2: the driver
    emitted `hook_denials` since 8.1.9 and the journal filtered it out,
    so ~90 denials were counted by hand. Plus the user's own `note`
    events, and the record saying what survives a rewrite."""

    def test_the_new_notable_events_reach_the_record(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.event("hook_denials",
                   detail="evaluator: 3 authority denial(s)")
        loop.event("note", detail="swapped SIM_MODEL by hand", by="user")
        loop.event("stop_adjudicated", detail="Phase 1, Step 1: REPLAN")
        loop.event("monitor_overruled", detail="INTERVENE on old noise")
        st = {"phase": "done", "iteration": 1, "replans": 0,
              "spent_usd": 1.0, "started": "2026-09-02T10:00:00+00:00",
              "started_epoch": loop.time.time()}
        text = loop.write_journal(self.write_goal(), st).read_text()
        for needle in ("hook_denials", "3 authority denial",
                       "swapped SIM_MODEL", "stop_adjudicated",
                       "monitor_overruled",
                       "Only the `## Feedback` block survives"):
            self.assertIn(needle, text)


class TestNoteCLI(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 4: every loop had
    a manual change made under the running driver and none was recorded
    at the moment it happened. `loop.py note "<text>"` is the record."""

    def note(self, *extra):
        return subprocess.run(
            [sys.executable, str(HERE / "loop.py"), "note", *extra],
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.tmp)},
            capture_output=True, text=True)

    def test_a_note_is_an_event_the_journal_shows(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        r = self.note("deleted iterations 1-4 checkpoints to free disk")
        self.assertEqual(r.returncode, 0, r.stderr)
        ev = [e for e in self.events() if e["event"] == "note"]
        self.assertEqual(len(ev), 1)
        self.assertIn("checkpoints", ev[0]["detail"])
        self.assertEqual(ev[0].get("by"), "user")

    def test_an_empty_note_is_refused(self):
        loop.save(loop.STATE, {"phase": "iterate"})
        r = self.note()
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage", r.stderr)
        self.assertEqual(self.events(), [])


class TestJournalNesting(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 7c/7d: 22 files
    carried 53 `## Request` sections. The record's header sentence
    names `## Feedback`, and the split landed on it."""

    def state(self):
        return {"phase": "done", "iteration": 1,
                "started": "2026-07-31T10:22:18+00:00",
                "started_epoch": loop.time.time()}


class TestTemplateDrift(DriverCase):
    """Four deployments hot-patched the same three defects and none of
    the eleven patches came home."""

    def setUp(self):
        super().setUp()
        (self.tmp / "CLAUDE.md").write_text(
            "# Concept-Driven Development (CDD) 8.1.20\n")
        (self.tmp / "skills").mkdir(exist_ok=True)
        (self.tmp / "skills" / "x.md").write_text("skill\n")
        (self.tmp / ".claude" / "settings.local.json").write_text("{}")

    def test_no_manifest_is_reported_as_such(self):
        self.assertIsNone(loop.template_drift())
        self.assertEqual(loop.framework_label(), "8.1.20 (no manifest)")

    def test_a_pristine_tree_reports_the_release(self):
        loop.write_manifest()
        self.assertEqual(loop.framework_label(), "8.1.20")
        self.assertEqual(loop.template_drift(), ("8.1.20", []))
        files = json.loads(loop.MANIFEST.read_text())["files"]
        self.assertIn("CLAUDE.md", files)
        self.assertIn("skills/x.md", files)
        self.assertNotIn(".claude/settings.json", files)
        self.assertNotIn(".claude/settings.local.json", files)
        self.assertNotIn(".claude/driver/manifest.json", files)

    def test_a_hot_patched_tree_names_the_file(self):
        loop.write_manifest()
        hook = self.tmp / ".claude" / "hooks" / "enforce_authority.py"
        hook.write_text(hook.read_text() + "# local fix\n")
        (self.tmp / "skills" / "x.md").unlink()           # missing too
        version, changed = loop.template_drift()
        self.assertEqual(changed, [".claude/hooks/enforce_authority.py",
                                   "skills/x.md"])
        self.assertEqual(loop.framework_label(),
                         "8.1.20+local(2: enforce_authority.py, x.md)")
        loop.machinery()
        drift = [e for e in self.events() if e["event"] == "template_drift"]
        self.assertEqual(len(drift), 1)
        self.assertIn("format-patch", drift[0]["detail"])

    def test_a_pristine_tree_emits_no_drift_event(self):
        loop.write_manifest()
        loop.machinery()
        self.assertNotIn("template_drift",
                         [e["event"] for e in self.events()])

    def test_the_journal_and_status_carry_the_label(self):
        loop.write_manifest()
        (self.tmp / "Plan.md").write_text(PLAN)
        cfg = self.write_goal()
        text = loop.write_journal(cfg, {
            "phase": "done", "iteration": 1, "replans": 0,
            "spent_usd": 0.0, "started": "2026-10-15T10:00:00+08:00",
            "started_epoch": loop.time.time()}).read_text()
        self.assertIn("- framework: 8.1.20", text)


class TestJournalKeepsWhatARetroNeeds(DriverCase):
    """journal/retro-20261015-cross-project.md, section 2C."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def state(self):
        return {"phase": "done", "iteration": 3, "replans": 1,
                "spent_usd": 1.0, "started": "2026-10-15T10:00:00+08:00",
                "started_epoch": loop.time.time()}

    def test_c1_a_long_gate_wait_is_in_the_record(self):
        cfg = self.write_goal()
        loop.event("approval_waiting", gate="plan",
                   detail="plan gate open 4.0h; approve when ready")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertIn("**approval_waiting**", text)

    def test_c2_a_streak_of_dead_sessions_is_one_line(self):
        cfg = self.write_goal()
        for _ in range(5):
            loop.event("session_died", detail="generator: EAI_AGAIN")
        loop.event("escalate", detail="no usable verdict")
        loop.event("session_died", detail="evaluator: 529")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertEqual(text.count("**session_died**"), 2)
        self.assertIn("×5 **session_died** — generator: EAI_AGAIN", text)
        self.assertIn("**escalate** — no usable verdict", text)
        # order is kept: the streak is flushed before the escalation
        self.assertLess(text.index("×5"), text.index("**escalate**"))

    def test_c2_a_replan_reason_is_not_cut_mid_sentence(self):
        cfg = self.write_goal()
        reason = "plan defect: " + "the Spec contradicts Goal.md " * 12
        loop.LEDGER.write_text(json.dumps(
            {"ts": "t", "iteration": 2, "ticket": "Phase 1, Step 1",
             "attempt": 1, "verdict": "REPLAN", "reason": reason,
             "evidence": [], "criteria": []}) + "\n")
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertGreater(len(reason), 120)
        self.assertIn(reason, text)

    def test_c8_hook_denials_event_quotes_the_denial(self):
        self.write_goal()
        log = self.tmp / "logs" / "denials.log"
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
        self.addCleanup(lambda: setattr(loop, "subprocess", real))
        loop.claude({}, "generator", "p")
        den = [e for e in self.events() if e["event"] == "hook_denials"]
        self.assertEqual(len(den), 1)
        self.assertIn("1 authority denial", den[0]["detail"])
        self.assertIn("Core files are read-only", den[0]["detail"])
        self.assertIn("echo x > Plan.md", den[0]["detail"])
        self.assertIn("net=target token=plan.md", den[0]["detail"])


class TestBudgetReloadAndCaps(DriverCase):

    def test_reload_merges_not_replaces(self):
        """An edit that dropped a key reverted that cap to the Python
        default -- for `max_usd`, to no cap at all."""
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        self.write_goal(budgets={"max_iterations": 12})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"],
                         {"max_iterations": 12, "max_usd": 10})

    def test_reload_refuses_a_cap_that_is_not_a_number(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10})
        self.write_goal(budgets={"max_iterations": 8, "max_usd": "20"})
        loop.reload_budgets(cfg)
        self.assertEqual(cfg["budgets"]["max_usd"], 10)
        self.assertTrue(any(e["event"] == "budgets_rejected"
                            for e in self.events()))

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
        """`replans > cap` was first read after the Planner of replan
        cap+1 had been paid for."""
        self.assertEqual(self.replan(4), [])
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("max_replans", esc[0]["detail"])
        self.assertEqual(loop.load(loop.STATE, {}).get("replan_reason"),
                         "the premise was wrong",
                         "the queued replan must survive a raised cap")

    def test_a_replan_at_the_cap_is_still_planned(self):
        self.assertEqual(self.replan(3), ["planner"])


class TestHookFailsClosed(DriverCase):

    def dies(self):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.machinery()
        return err.getvalue()

    def test_every_pretooluse_hook_blocks_on_failure(self):
        """A hook that crashes, times out or is missing is ALLOWED by
        default (cli_contract.sh); only `onFailure: block` denies."""
        shipped = json.loads((HERE.parent / "settings.json").read_text())
        hooks = [h for grp in shipped["hooks"]["PreToolUse"]
                 for h in grp["hooks"]]
        self.assertTrue(hooks)
        for h in hooks:
            self.assertEqual(h.get("onFailure"), "block", h)

    def test_machinery_refuses_a_hook_wired_to_fail_open(self):
        s = json.loads(loop.SETTINGS.read_text())
        for grp in s["hooks"]["PreToolUse"]:
            for h in grp["hooks"]:
                h.pop("onFailure", None)
        loop.SETTINGS.write_text(json.dumps(s))
        self.assertIn("onFailure", self.dies())

    def test_machinery_denies_a_protected_write(self):
        loop.machinery()                       # the real hook: passes
        self.assertTrue(any(e["event"] == "machinery_ok"
                            for e in self.events()))
        self.assertFalse((self.tmp / "logs" / "denials.log").exists(),
                         "the self-test must not log a denial of its own")

    def test_machinery_fails_when_the_hook_does_not_deny(self):
        (self.tmp / ".claude" / "hooks" / "enforce_authority.py"
         ).write_text("import sys\nsys.exit(0)\n")
        self.assertIn("did not deny", self.dies())

    def test_machinery_fails_when_hook_crashes(self):
        (self.tmp / ".claude" / "hooks" / "enforce_authority.py"
         ).write_text("raise RuntimeError('boom')\n")
        self.assertIn("did not deny", self.dies())


class TestSymlinkedVenvIsIgnored(DriverCase):
    """8.2.5, journal/from-ifw-retro-20261201.md (L1c note): `.venv/`
    does not match the symlink seed_goal_files() makes."""

    def test_a_linked_venv_stays_out_of_a_feature_commit(self):
        loop.sh("git init -q .")
        real = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, real, True)
        (self.tmp / ".venv").symlink_to(real, target_is_directory=True)
        (self.tmp / ".gitignore").write_text(".venv/\n")
        loop.ensure_gitignore()
        status = loop.sh("git status --porcelain -uall").stdout
        self.assertNotIn(".venv", status)


class TestDieNamesTheCommand(DriverCase):
    """8.2.7: a refused `close` printed `!! LOOP NOT STARTED` over its
    reason (journal/from-toy-826-20261201.md)."""

    def test_a_refused_signoff_names_signoff(self):
        self.write_goal()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                self.run_cmd("signoff")
        self.assertIn("!! loop.py signoff: REFUSED", err.getvalue())
        self.assertNotIn("LOOP NOT STARTED", err.getvalue())

    def test_a_start_keeps_its_heading(self):
        self.assertEqual(loop.DIE_HEAD, "LOOP NOT STARTED")


class TestProjectConfig(DriverCase):
    """8.3.0: what was set for the maintainer -- the Taipei clock, the
    4-hour gate reminder, the default models -- is a project's choice,
    in `.claude/cdd.json`."""

    def cdd(self, obj):
        p = self.tmp / ".claude" / "cdd.json"
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))

    def test_no_file_means_the_system_clock(self):
        want = datetime.now().astimezone().utcoffset()
        got = datetime.fromisoformat(loop.now()).utcoffset()
        self.assertEqual(got, want)

    def test_the_hook_logs_on_the_same_clock(self):
        self.cdd({"timezone": "Asia/Kolkata"})
        env = {**os.environ, "CDD_ROLE": "generator", "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": str(self.tmp)}
        subprocess.run([sys.executable, str(HOOK)], env=env, text=True,
                       capture_output=True, input=json.dumps(
                           {"tool_name": "Write", "tool_input": {
                               "file_path": str(self.tmp / "goal.json")}}))
        line = (self.tmp / "logs" / "denials.log").read_text()
        self.assertRegex(line.split("\t")[0], r"\+05:30$")

    def test_a_broken_file_stops_the_loop_before_anything_runs(self):
        for bad in ("{not json", {"timezone": "Mars/Olympus"},
                    {"timzone": "UTC"}, {"budgets": {"max_usd": "ten"}},
                    {"models": {"planner": "opus"}},
                    {"gate_remind_hours": 0}):
            self.cdd(bad)
            self.write_goal()
            with self.assertRaises(SystemExit, msg=str(bad)):
                loop.machinery()

    def test_models_and_effort_fall_back_to_it_before_the_builtins(self):
        self.cdd({"models": {"evaluator_audit": "claude-sonnet-5-5"},
                  "effort": {"generator": "high"}})
        cfg = self.write_goal()
        self.assertEqual(loop.session_choice(cfg, "evaluator", "audit"),
                         ("evaluator_audit", "claude-sonnet-5-5", "high"))
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "high")
        cfg["effort"] = {"generator": "low"}          # goal.json wins
        self.assertEqual(loop.session_choice(cfg, "generator")[2], "low")


class TestInit(DriverCase):
    """8.3.1, from walking `init` as a new user: it wrote the time zone
    only, --force wiped every other key, and a missing or logged-out CLI
    surfaced only at the first `start`."""

    def setUp(self):
        super().setUp()
        for n in ("cli_problem", "backend_problem", "asks_allowed", "ask"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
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

    def test_a_file_that_does_not_parse_needs_force(self):
        (self.tmp / ".claude" / "cdd.json").write_text("{oops")
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.init()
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


class TestOtherCliWiring(DriverCase):
    """8.3.0, measured: Cursor ignores `onFailure` in Claude's settings
    (a crashed hook let the write through), and either CLI silently
    skips a hooks file that does not parse."""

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

    def test_the_selftest_passes_as_each_cli_calls_the_hook(self):
        for via in ("", "cursor", "agy"):
            self.assertEqual(loop.hook_selftest(via), "", via)

    def test_machinery_refuses_an_unwired_cli(self):
        self.addCleanup(setattr, loop, "require_backend",
                        loop.require_backend)
        loop.require_backend = lambda b: None
        self.write_goal(models=dict(loop.DEFAULT_MODELS,
                                    evaluator="cursor:grok-4.7-high"))
        with self.assertRaises(SystemExit):
            loop.machinery()
        self.wire("cursor", loop.HOOK_WIRING["cursor"][1])
        loop.machinery()

    def test_init_wires_each_cli_and_points_agents_md_at_claude_md(self):
        for n in ("cli_problem", "backend_problem"):
            self.addCleanup(setattr, loop, n, getattr(loop, n))
        loop.cli_problem = lambda: ""
        loop.backend_problem = lambda b: ""
        (self.tmp / "AGENTS.md").write_text("# Ours\n")
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                loop.phase_init(["init", "--yes", "--tools",
                                 "claude,cursor,agy"])
        for b in ("cursor", "agy"):
            self.assertEqual(loop.wiring_problem(b), "", b)
        text = (self.tmp / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# Ours"))
        self.assertEqual(text.count("CLAUDE.md"), 1)


class TestManifestShipsWhatIsTracked(DriverCase):
    """A git-ignored file the CLI leaves under .claude/ is not a template."""

    def test_an_untracked_file_is_not_in_the_manifest(self):
        loop.sh("git init -q . && git config user.email t@t && "
                "git config user.name t")
        (self.tmp / "CLAUDE.md").write_text("# CDD 9.9\n")
        loop.sh("git add CLAUDE.md .claude && git commit -qm x")
        (self.tmp / ".claude" / "scheduled_tasks.lock").write_text("{}")
        m = loop.load(loop.write_manifest(), {})
        self.assertIn(".claude/hooks/enforce_authority.py", m["files"])
        self.assertNotIn(".claude/scheduled_tasks.lock", m["files"])

