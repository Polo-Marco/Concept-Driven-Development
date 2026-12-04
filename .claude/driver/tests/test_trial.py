"""Trials: launch, exit codes, stall, deadline, kill."""
import contextlib
import io
import itertools
import json
import os
import subprocess
import types
from unittest import mock

from harness import DriverCase, FakeClock, PLAN, VALID_GOAL, loop


GPU_UTIL_REAL = loop.gpu_util          # 8.3.2: DriverCase stubs it


class TestRunTrial(DriverCase):

    def test_no_trial_field_is_a_noop(self):
        st = {"iteration": 1}
        self.assertTrue(loop.run_trial("T", "no fields here", st,
                                       self.write_goal()))

    def test_gpu_hours_billed_from_trial_start(self):
        """v8.0 reset t0 on every poll, so only the last interval was
        ever billed and max_gpu_hours could not trip."""
        clock = FakeClock(step=1800.0)          # 30 min per sleep()
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.2\n**Monitor Profile:** none"
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        loop.run_trial("T", body, st, cfg)
        # The fake clock advances well past an hour; billing must reflect
        # elapsed-since-start, not since-last-poll.
        self.assertGreater(st["gpu_hours"], 0.4)

    def test_killed_trial_returns_false(self):
        """v8.0 returned True after a crash-class kill, so the Evaluator
        graded a truncated run."""
        clock = FakeClock(step=600.0)
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 2}
        body = ("**Trial:** echo CUDA out of memory; sleep 30\n"
                "**Monitor Profile:** kill_on: `CUDA out of memory`")
        self.assertFalse(loop.run_trial("T", body, st, cfg))
        self.assertTrue(any(e["event"] == "trial_killed"
                            for e in self.events()))
        self.assertGreater(st["gpu_hours"], 0.0,
                           "a killed trial must still be billed")


class TestWhereTheTimeWent(DriverCase):
    """8.3.2: the GPU's idle share was computed by hand once (opd-pipe:
    trials 68.5 h of 126.4 h runtime) and never measured inside a trial."""

    def test_a_trial_records_its_hours_and_gpu_utilisation(self):
        loop.time = FakeClock(step=30.0)
        samples = itertools.chain([40.0, 80.0], itertools.repeat(60.0))
        loop.gpu_util = lambda: next(samples)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.3\n**GPUs:** 2\n**Monitor Profile:** x"
        self.assertTrue(loop.run_trial("T", body, st, self.write_goal()))
        self.assertGreater(st["trial_hours"], 0)
        self.assertAlmostEqual(st["gpu_hours"], 2 * st["trial_hours"],
                               places=2)
        self.assertGreaterEqual(st["gpu_util"]["n"], 2)
        done = [e for e in self.events() if e["event"] == "trial_done"][0]
        self.assertIsNotNone(done["gpu_util"])
        self.assertIn("GPU util mean", done["detail"])

    def test_no_gpu_means_no_samples_and_no_error(self):
        loop.time = FakeClock(step=30.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        st = {"iteration": 1}
        loop.run_trial("T", "**Trial:** sleep 0.2\n**Monitor Profile:** x",
                       st, self.write_goal())
        self.assertNotIn("gpu_util", st)
        done = [e for e in self.events() if e["event"] == "trial_done"][0]
        self.assertIsNone(done["gpu_util"])

    def test_gpu_util_reads_nvidia_smi_and_skips_na(self):
        real = GPU_UTIL_REAL
        with mock.patch.object(loop.shutil, "which", lambda _: "/x"), \
                mock.patch.object(loop.subprocess, "run", lambda *a, **k:
                                  types.SimpleNamespace(
                                      stdout="30\n[N/A]\n50\n")):
            self.assertEqual(real(), 40.0)
        with mock.patch.object(loop.shutil, "which", lambda _: None):
            self.assertIsNone(real())

    def test_the_journal_splits_runtime_and_calendar(self):
        st = {"trial_hours": 6.0, "gate_hours": 2.0,
              "gpu_util": {"sum": 140.0, "n": 2},
              "roles": {"evaluator": {"minutes": 180},
                        "generator": {"minutes": 60},
                        "monitor": {"minutes": 30}}}
        lines = loop.time_lines(st, 10.0, 15.0)
        self.assertIn("trials held the GPU 6.0h (60 % of runtime)", lines[0])
        self.assertIn("evaluator 3.0h", lines[0])
        self.assertNotIn("monitor", lines[0])       # it runs in the trial
        self.assertNotIn(" · driver", lines[0])     # 10 - 6 - 4 = 0
        self.assertEqual(lines[1], "- not running: gates 2.0h · "
                                   "driver down 3.0h")
        self.assertIn("mean 70 %", lines[2])


class TestTrialExitCode(DriverCase):
    """8.1 rewrote run_trial to stop grading incomplete trials, but only
    covered the exits the DRIVER causes (budget kill, Monitor kill). A
    trial that died on its own was still reported as completed, so a
    stale artifact on disk could be graded as its output."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_nonzero_exit_is_not_a_completed_trial(self):
        st = {"iteration": 1}
        body = "**Trial:** exit 7\n**Monitor Profile:** none"
        self.assertFalse(loop.run_trial("T", body, st, self.write_goal()))
        ev = [e for e in self.events() if e["event"] == "trial_failed"]
        self.assertEqual(len(ev), 1)
        self.assertIn("exited 7", ev[0]["detail"])

    def test_zero_exit_still_completes(self):
        st = {"iteration": 2}
        body = "**Trial:** true\n**Monitor Profile:** none"
        self.assertTrue(loop.run_trial("T", body, st, self.write_goal()))
        self.assertFalse(any(e["event"] == "trial_failed"
                             for e in self.events()))

    def test_crash_faster_than_one_poll_is_still_caught(self):
        """The loop-1 regression: the trial died at 1m42s against a
        5-minute poll interval, so no Monitor session ever ran and the
        exit code was the only thing left that could notice."""
        calls = []
        loop.claude = lambda *a, **k: (calls.append(1)
                                       or '{"status": "HEALTHY"}')
        cfg = self.write_goal(monitor={"interval_min": 999})
        body = "**Trial:** exit 1\n**Monitor Profile:** none"
        self.assertFalse(loop.run_trial("T", body, {"iteration": 3}, cfg))
        self.assertEqual(calls, [], "no Monitor ran on this path")


class TestTrialCommandQuoting(DriverCase):
    """v8.1.3, same seam as TestBoundaryParsing, worse consequence.

    A Planner with the markdown habit writes ``**Trial:** `python3
    train.py` ``. run_trial hands that to Popen(shell=True), where
    backticks are command substitution: the inner command runs, then its
    stdout is executed as a command. It never fired in the toy run only
    because build tickets have no Trial field."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_backticked_trial_reaches_popen_bare(self):
        seen = []
        real = loop.subprocess

        class FakeProc:
            returncode = 0

            def poll(self):
                return 0

        loop.subprocess = types.SimpleNamespace(
            Popen=lambda cmd, **kw: (seen.append(cmd) or FakeProc()),
            STDOUT=real.STDOUT)
        body = ("**Trial:** `python3 train.py --lr 0.1`\n"
                "**Monitor Profile:** none")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.write_goal()))
        self.assertEqual(seen, ["python3 train.py --lr 0.1"])

    def test_the_inner_command_output_is_not_executed(self):
        """The consequence, through a real shell. Unstripped, the
        substitution runs `echo` and the outer shell then executes what
        it printed, creating the file. Stripped, the trial merely prints
        it."""
        body = ("**Trial:** `echo touch pwned`\n"
                "**Monitor Profile:** none")
        loop.run_trial("T", body, {"iteration": 2}, self.write_goal())
        self.assertFalse((self.tmp / "pwned").exists(),
                         "the Trial field was evaluated as a command, "
                         "not run as one")


class TestTrialLogPerAttempt(DriverCase):
    """v8.1.5: a RETRY destroyed the evidence that caused it.

    Observed live, first experiment toy run (2026-07-30). The trial log
    was named `logs/trial-<iteration>.log` and opened "w", but run_trial
    is called once per ATTEMPT, not per iteration. Attempt 1 died on a
    `nan_loss` the Monitor classified INTERVENE; attempt 2 relaunched
    and truncated the log to 9 lines. The only surviving record of why
    the loop retried was the ledger's one-line reason -- the log tail
    the Monitor actually judged was gone.

    Appending would be worse, not better: the Monitor reads the tail,
    so a relaunch would inherit the previous attempt's failure lines and
    could classify a healthy run as crashing. One file per attempt.
    """

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)     # never reaches a poll
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_each_attempt_writes_its_own_log(self):
        cfg = self.write_goal()
        st = {"iteration": 1}
        loop.run_trial("T", "**Trial:** echo first attempt\n"
                            "**Monitor Profile:** none", st, cfg, 1)
        loop.run_trial("T", "**Trial:** echo second attempt\n"
                            "**Monitor Profile:** none", st, cfg, 2)
        logs = sorted(p.name for p in (self.tmp / "logs").glob("trial-*"))
        self.assertEqual(logs, ["trial-1-1.log", "trial-1-2.log"])
        self.assertIn("first attempt",
                      (self.tmp / "logs" / "trial-1-1.log").read_text())

    def test_the_generator_is_not_handed_a_path_the_driver_truncates(self):
        """The latent half: phase_iterate told the Generator to tee its
        ticket output to the same `logs/trial-<iteration>.log` the trial
        then reopened "w"."""
        cfg = self.write_goal()
        (self.tmp / "Plan.md").write_text(PLAN)
        self.results({"metrics": {"acc": 0.5}})
        prompts = []

        def fake(_st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator":
                loop.VERDICT.write_text(json.dumps(
                    {"verdict": "PASS", "reason": "ok"}))
            return "done"
        loop.claude = fake
        loop.git_commit = lambda msg: "abc1234"
        st = self.iterate_state()
        loop.phase_iterate(cfg, st)
        gen = [p for r, p in prompts if r == "generator"]
        self.assertTrue(gen)
        for p in gen:
            self.assertNotIn("logs/trial-", p,
                             "the driver handed the Generator a log "
                             "path it truncates for the trial")


class TestKillReachesTheTrial(DriverCase):
    """v8.1.5: `trial_killed` was a claim the driver could not back up.

    First experiment toy run (2026-07-30), reconstructed from the event
    timestamps. The trial started ~15:03:59; the Monitor classified
    INTERVENE and the driver logged `trial_killed` at 15:05:10. The
    trial log then went on to gain `step 20/40` and `FATAL: loss
    diverged to nan` -- lines the harness prints at trial_start+100s,
    i.e. ~15:05:39, twenty-nine seconds AFTER the driver said it had
    killed the run.

    Cause: `Popen(cmd, shell=True)` makes the shell the direct child,
    and the Planner's Trial field is `train.py && report.py`, which no
    shell can optimise into an exec. `proc.kill()` therefore reaped the
    shell and orphaned the trainer. In the toy that was harmless -- the
    injected fault aborted it 30s later. On a real experiment goal the
    driver would report a kill, launch the RETRY's trial, and leave two
    trials on one GPU with the "dead" one still holding its memory.

    Same family as the trial exit code and the unchecked git_commit:
    assuming an external process did what we asked because nobody
    looked.
    """

    def test_intervene_kills_the_process_behind_the_shell(self):
        import time as real_time

        class Clock(FakeClock):
            def sleep(self, _sec):
                for _ in range(100):      # let the child really start
                    if pid_file.exists() and pid_file.read_text():
                        break
                    real_time.sleep(0.02)
                self.t += self.step

        loop.time = Clock(step=60)        # first sleep reaches the poll
        pid_file = self.tmp / "child.pid"
        # `true &&` forces a real shell: a bare single command is exec'd
        # by sh, which would hide the defect entirely.
        body = ("**Trial:** true && python3 -c \""
                "import os, time, pathlib; "
                f"pathlib.Path(r'{pid_file}').write_text(str(os.getpid()));"
                " print('loss=nan', flush=True); time.sleep(30)\"\n"
                "**Monitor Profile:** kill_on: loss=nan")
        cfg = self.write_goal(monitor={"interval_min": 1})

        self.assertFalse(loop.run_trial("T", body, {"iteration": 1}, cfg))
        self.assertTrue(pid_file.exists(), "the child never started -- "
                        "the test proves nothing")
        pid = int(pid_file.read_text())
        real_time.sleep(0.3)
        with self.assertRaises(
                OSError,
                msg=f"pid {pid} survived the kill: the driver reaped the "
                    f"shell and orphaned the trial"):
            os.kill(pid, 0)


class TestTrialRunsUnderBash(DriverCase):
    """journal/from-agentrl-retro-20260902.md problem 3: `shell=True` is
    /bin/sh, which is dash on Ubuntu, so a Trial using the framework's
    own `${BASH_SOURCE[0]}` idiom broke the moment a Phase became one."""

    def setUp(self):
        super().setUp()
        loop.time = FakeClock(step=0.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def test_a_bash_only_idiom_runs(self):
        body = ("**Trial:** [[ -n ${BASH_VERSION:-} ]] && [[ 1 == 1 ]]\n"
                "**Monitor Profile:** none")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.write_goal()))


class TestDriverDecidesStall(DriverCase):
    """journal/from-agentrl-retro-20260918.md, problem 1: five healthy
    trials killed on a Monitor `stall` verdict; the driver was patched
    three times in three days toward one rule -- the driver's clock
    decides, the Monitor only reports."""

    def setUp(self):
        super().setUp()
        # A clock that starts at the real time so mtimes are comparable.
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        self.cfg = self.write_goal(monitor={"interval_min": 1})

    def monitor(self, **verdict):
        loop.claude = lambda *a, **k: json.dumps(verdict)

    def stamp_log(self, age_seconds):
        """Popen wrapper that sets the trial log's mtime relative to the
        REAL clock. The fake clock drifts +600 s per poll, so a fresh
        file is stamped far in the future; an old one far in the past."""
        real_popen = loop.subprocess.Popen

        def popen(*a, **k):
            proc = real_popen(*a, **k)
            t = self._real_time.time() - age_seconds
            os.utime(k["stdout"].name, (t, t))
            return proc
        loop.subprocess = types.SimpleNamespace(
            run=loop.subprocess.run, Popen=popen,
            STDOUT=loop.subprocess.STDOUT)

    def test_a_fresh_log_is_not_a_stall(self):
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** stall_min: 120"
        st = {"iteration": 1}
        # v8.1.18: 10**9, not 10**7. The fake clock advances 600 s per
        # poll while the real `sleep` runs, so on a fast machine the
        # loop spun past a +10**7 s stamp in ~16,700 polls and the
        # driver raised a real stall -- the test depended on CPU speed.
        self.stamp_log(-10 ** 9)                    # written "later"
        self.assertTrue(loop.run_trial("T", body, st, self.cfg))
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("trial_killed", kinds)

    def test_without_stall_min_the_driver_never_kills_on_stall(self):
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom only"
        self.stamp_log(10 ** 6)                      # silent for days
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1},
                                       self.cfg))
        self.assertNotIn("trial_killed",
                         [e["event"] for e in self.events()])

    def test_kill_on_strings_are_read_from_the_profile(self):
        self.assertEqual(loop.kill_signatures(
            "known: x\nkill_on: `CUDA error`, 'Traceback', nan_loss\n"
            "stall_min: 30"), ["CUDA error", "Traceback", "nan_loss"])
        self.assertEqual(loop.kill_signatures("stall_min: 30"), [])

    def test_the_documented_one_line_profile_parses(self):
        """preview.3 live (agy's verified contract blocker): the form
        task-ticket-format.md shows read `X`; `stall_min: 5`;` as the
        kill string, and the last write path kept its "`."."""
        line = ("`kill_on: SWEEP-FATAL`; `stall_min: 5`; "
                "`writes: results/trial.json, results/sweep.json`.")
        self.assertEqual(loop.kill_signatures(line), ["SWEEP-FATAL"])
        self.assertEqual(loop.stall_profile(line),
                         (5, ["results/trial.json", "results/sweep.json"]))

    def test_the_driver_raises_a_stall_the_monitor_missed(self):
        """The trial log stopped 3 h ago, stall_min is 30, the Monitor
        says HEALTHY: the driver kills, and names its own clock."""
        self.monitor(status="HEALTHY")
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** stall_min: 30"
        st = {"iteration": 2}
        self.stamp_log(3 * 3600)
        self.assertFalse(loop.run_trial("T", body, st, self.cfg))
        killed = [e for e in self.events() if e["event"] == "trial_killed"]
        self.assertTrue(killed and "stall" in killed[0]["detail"])

    def test_declared_writes_paths_count_as_progress(self):
        """A checkpoint written a minute ago is progress even when the
        log itself went quiet (v8d: the log was quiet while the store
        was being written)."""
        self.monitor(status="HEALTHY")
        store = self.tmp / "store" / "ckpt"
        store.mkdir(parents=True)
        ckpt = store / "step-12.pt"
        ckpt.write_text("x")
        t = self._real_time.time() + 10 ** 9        # written "later"
        os.utime(ckpt, (t, t))
        body = ("**Trial:** sleep 0.3\n**Monitor Profile:**\n"
                "- stall_min: 30\n- writes: store/\n- noise: none")
        self.stamp_log(3 * 3600)                    # the log went quiet
        self.assertTrue(loop.run_trial("T", body, {"iteration": 3},
                                       self.cfg))

    def test_stall_profile_parses_both_keys(self):
        self.assertEqual(loop.stall_profile(
            "poll 10 min; stall_min: 45; writes: `results/`, logs/x.log"),
            (45, ["results/", "logs/x.log"]))
        self.assertEqual(loop.stall_profile("cuda_oom, nan_loss"),
                         (None, []))


class TestOutcomeBlockCounts(DriverCase):
    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)

    def state(self):
        return {"phase": "done", "iteration": 3, "replans": 1,
                "spent_usd": 1.0, "gpu_hours": 2.5,
                "review_rounds": 2,
                "review_log": ["replan #0 revision 0: REVISE -- first "
                               "review, uncounted",
                               "replan #0 revision 1: REVISE",
                               "replan #0 revision 2: OK"],
                "started": "2026-10-15T10:00:00+08:00",
                "started_epoch": loop.time.time()}

    def test_c4_review_rounds_gpu_hours_monitor_and_trials(self):
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 20})
        for s in ("HEALTHY", "HEALTHY", "INTERVENE", "HEALTHY"):
            loop.event("monitor", detail=s)
        loop.event("trial_done", detail="Phase 1, Step 1 attempt 1: 83 min "
                                        "wall, exit 0, Deadline 20 min",
                   minutes=83.0, exit=0)
        text = loop.write_journal(cfg, self.state()).read_text()
        self.assertIn("- gpu-hours: 2.50 / 20", text)
        self.assertIn("- contract review: 3 round(s) bought, 2 of them "
                      "re-reviews after a REVISE (cap 6)", text)
        self.assertIn("- trial checks: 4 poll(s) · 1 kill(s) on stall or "
                      "kill_on", text)
        self.assertIn("## Trials", text)
        self.assertIn("83 min wall, exit 0, Deadline 20 min", text)
        self.assertIn("## Sign-off", text)

    def test_c4_run_trial_records_its_wall_time(self):
        clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom\n"
        loop.run_trial("Phase 1, Step 1", body, {"iteration": 2}, cfg, 1)
        done = [e for e in self.events() if e["event"] == "trial_done"]
        self.assertEqual(len(done), 1)
        self.assertIn("Phase 1, Step 1 attempt 1:", done[0]["detail"])
        self.assertIn("exit 0", done[0]["detail"])
        self.assertGreater(done[0]["minutes"], 0)


class TestDeadlineIsReadNotEnforced(DriverCase):
    """JEVI: a 4x-under Deadline had no effect because nothing read it;
    EBFT M3 polled a 25 h trial 137 times for no decision."""

    BODY = ("**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom\n"
            "**Deadline:** 24 × 5.0 min × 1.5 = 180 min "
            "(source: logs/trial-3-1.log)\n")

    def test_the_last_minutes_figure_is_the_deadline(self):
        self.assertEqual(loop.deadline_minutes(self.BODY), 180.0)
        self.assertIsNone(loop.deadline_minutes("**Trial:** x\n"))

    def test_the_poll_interval_grows_with_the_deadline(self):
        cfg = {"monitor": {"interval_min": 10}}
        self.assertEqual(loop.monitor_interval_min(cfg, None), 10)
        self.assertEqual(loop.monitor_interval_min(cfg, 180), 10)
        self.assertEqual(loop.monitor_interval_min(cfg, 1500), 50)
        self.assertEqual(loop.monitor_interval_min({}, 1500), 50)

    def test_overrunning_the_deadline_warns_once_and_never_kills(self):
        clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = clock
        prompts = []

        def monitor(st, role, prompt, *a, **k):
            prompts.append(prompt)
            return json.dumps({"status": "HEALTHY"})
        loop.claude = monitor
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = ("**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom\n"
                "**Deadline:** 1 × 2 min × 1.5 = 3 min\n")
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1}, cfg))
        warned = [e for e in self.events() if e["event"] == "deadline_exceeded"]
        self.assertEqual(len(warned), 1, "warn once, not every poll")
        self.assertIn("Not a kill", warned[0]["detail"])
        self.assertNotIn("trial_killed", [e["event"] for e in self.events()])


class TestTrialFailingTwiceIsAdjudicated(DriverCase):
    """JEV loop 3: a vLLM OOM was relaunched verbatim (Protocol #5 is for
    nondeterministic deaths) and bought nothing."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, loop, "run_trial", loop.run_trial)
        self.cfg = self.write_goal(type="experiment")
        (self.tmp / "Plan.md").write_text(
            PLAN.replace("**Boundary:** src/\n",
                         "**Boundary:** src/\n**Trial:** false\n", 1))
        loop.git_commit = lambda msg: "abc1234"
        loop.run_trial = lambda *a, **k: False       # every launch dies

    def drive(self, adjudication):
        prompts = []

        def fake(st, role, prompt, *a, **k):
            prompts.append((role, prompt))
            if role == "evaluator" and "trial-failure adjudication" in prompt:
                loop.VERDICT.write_text(json.dumps(adjudication))
            elif role == "evaluator" and "contract review" in prompt:
                loop.VERDICT.write_text(json.dumps({"verdict": "OK"}))
            return "STATUS: pass"
        loop.claude = fake
        st = self.iterate_state()
        loop.phase_iterate(self.cfg, st)
        return st, prompts

    def test_the_second_identical_death_goes_to_adjudication(self):
        st, prompts = self.drive({"verdict": "ESCALATE",
                                  "reason": "the Trial line OOMs by design"})
        adj = [p for r, p in prompts if "trial-failure adjudication" in p]
        self.assertEqual(len(adj), 1)
        self.assertIn("2 consecutive attempts", adj[0])
        verdicts = [r["verdict"] for r in self.ledger()]
        self.assertEqual(verdicts, ["RETRY", "ESCALATE"],
                         "one relaunch, then the adjudicator decides")
        ev = [e for e in self.events() if e["event"] == "stop_adjudicated"]
        self.assertTrue(ev and "(trial)" in ev[0]["detail"])

    def test_an_adjudicated_replan_takes_the_replan_route(self):
        loop.flush_pregate = lambda what: ""
        launches = []                       # two deaths, then it runs
        loop.run_trial = lambda *a, **k: (launches.append(1) or
                                          len(launches) > 2)
        st, prompts = self.drive({"verdict": "REPLAN",
                                  "reason": "the config needs a smaller "
                                            "batch; a fresh plan fixes it"})
        kinds = [e["event"] for e in self.events()]
        self.assertIn("replan", kinds)
        self.assertEqual(st["replans"], 1)
        self.assertEqual([r["verdict"] for r in self.ledger()][:2],
                         ["RETRY", "REPLAN"])


class TestBudgetReloadInsideTrial(DriverCase):
    """JEV loop 5: `status` read 12.2 / 20 GPU-h while run_trial killed
    the third seed against the 12.0 cap captured at dispatch."""

    def test_a_raised_gpu_cap_is_read_while_the_trial_runs(self):
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        # the FILE carries the raised cap ...
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 1_000_000})
        # ... the dispatch-time dict still carries the old, tiny one
        cfg["budgets"]["max_gpu_hours"] = 0.01
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom"
        self.assertTrue(loop.run_trial("T", body, {"iteration": 1}, cfg))
        kinds = [e["event"] for e in self.events()]
        self.assertNotIn("escalate", kinds)
        self.assertEqual(cfg["budgets"]["max_gpu_hours"], 1_000_000)

    def test_without_a_raise_the_cap_still_trips_during_the_trial(self):
        self.clock = FakeClock(start=self._real_time.time(), step=600.0)
        loop.time = self.clock
        loop.claude = lambda *a, **k: json.dumps({"status": "HEALTHY"})
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 0.01})
        body = "**Trial:** sleep 0.3\n**Monitor Profile:** cuda_oom"
        self.assertFalse(loop.run_trial("T", body, {"iteration": 1}, cfg))
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertTrue(esc and "budget" in esc[0]["detail"])


class TestGpuHoursCountGpus(DriverCase):
    """opd-pipe e007-l1b: 5.1 h wall on two GPUs was billed 5.1 GPU-h."""

    def test_the_field_is_parsed_and_defaults_to_one(self):
        self.assertEqual(loop.gpu_count("**GPUs:** 4\n**Trial:** x"), 4)
        self.assertEqual(loop.gpu_count("**GPUs:** 2 (A100)\n"), 2)
        self.assertEqual(loop.gpu_count("**Trial:** x"), 1)
        self.assertEqual(loop.gpu_count("**GPUs:** 0"), 0)   # preview.2: CPU-only

    def test_the_bill_is_wall_hours_times_gpus(self):
        clock = FakeClock(step=1800.0)          # 30 min per poll
        loop.time = clock
        cfg = self.write_goal(monitor={"interval_min": 1})
        st = {"iteration": 1}
        body = "**Trial:** sleep 0.2\n**GPUs:** 3\n**Monitor Profile:** none"
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        loop.run_trial("T", body, st, cfg)
        self.assertGreater(st["gpu_hours"], 0.0)
        # every poll is 0.5 wall-hours; billed x3 -> a multiple of 1.5
        self.assertAlmostEqual(st["gpu_hours"] / 1.5,
                               round(st["gpu_hours"] / 1.5), places=6)


class TestTrialIsNeverOrphaned(DriverCase):

    def test_monitor_exception_still_kills_the_trial(self):
        """Nothing wrapped the poll loop, so any exception on the
        Monitor path left the trial's process group running with no
        driver watching it."""
        loop.time = FakeClock(step=600.0)
        pidfile = self.tmp / "trial.pid"
        real_sleep = self._real_time.sleep

        def alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        def fake():
            for _ in range(300):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                real_sleep(0.01)
            raise RuntimeError("the poll path blew up")
        loop.gpu_util = fake
        cfg = self.write_goal(monitor={"interval_min": 1})
        body = (f"**Trial:** echo $$ > {pidfile}; sleep 30\n"
                f"**Monitor Profile:** none")
        try:
            with self.assertRaises(RuntimeError):
                loop.run_trial("T", body, {"iteration": 1}, cfg)
            pid = int(pidfile.read_text())
            real_sleep(0.3)
            self.assertFalse(alive(pid), "the trial outlived the driver's "
                                         "exception")
        finally:
            if pidfile.exists() and pidfile.read_text().strip():
                try:
                    os.killpg(int(pidfile.read_text()), 9)
                except (ProcessLookupError, PermissionError):
                    pass


class TestTrialFieldProse(DriverCase):
    """R0 baseline run, 2026-11-10 (toy_experiment on 8.2.1): the
    Planner wrote the command in backticks and a remark on the next
    line. The whole field went to bash, which died on the remark's own
    backtick -- attempt 1 of a trial that never started."""

    def run_field(self, value):
        loop.time = FakeClock(step=0.0)
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'
        out = self.tmp / "ran.txt"
        body = (f"**Trial:** {value.replace('OUT', str(out))}\n\n"
                f"**Monitor Profile:** none")
        ok = loop.run_trial("T", body, {"iteration": 1}, self.write_goal())
        return ok, out.read_text().strip() if out.exists() else None

    def test_a_remark_after_the_backticked_command_is_not_run(self):
        ok, ran = self.run_field(
            "`echo one > OUT`\n(the driver launches this; output goes "
            "to `logs/trial-1.log`)")
        self.assertTrue(ok)
        self.assertEqual(ran, "one")

    def test_a_multi_line_command_is_still_run_whole(self):
        ok, ran = self.run_field("echo one > OUT\necho two >> OUT")
        self.assertTrue(ok)
        self.assertEqual(ran, "one\ntwo")

    def test_command_substitution_inside_the_span_survives(self):
        ok, ran = self.run_field("`echo `echo inner` > OUT`")
        self.assertTrue(ok)
        self.assertEqual(ran, "inner")


class TestKillIsTermThenKill(DriverCase):
    """The driver's only kill was SIGKILL to the group: a trial could
    not close a file, stop a server or write what it had. Three loops in
    one deployment built an in-launch watchdog to stop themselves ahead
    of the driver (journal/from-taujudgeexp-retro-20261110.md, problem
    6). Probed 2026-11-10: a trial that handles SIGTERM cleans up; one
    that does not dies exactly as before."""

    def launch(self, script):
        out = self.tmp / "cleaned.txt"
        proc = subprocess.Popen(script.replace("OUT", str(out)), shell=True,
                                executable="/bin/bash", cwd=self.tmp,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._real_time.sleep(0.2)               # let the trap install
        return proc, out

    def stopped(self):
        return [e for e in self.events() if e["event"] == "trial_stopped"]

    def test_a_trial_that_handles_sigterm_cleans_up(self):
        proc, out = self.launch(
            "trap 'echo cleaned > OUT; exit 0' TERM; sleep 30 & wait")
        loop.kill_trial(proc)
        self.assertEqual(out.read_text().strip(), "cleaned")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(self.stopped()[0]["sigkill"])

    def test_a_trial_that_ignores_sigterm_is_killed_after_the_grace(self):
        loop.KILL_GRACE_SECONDS, real = 0.2, loop.KILL_GRACE_SECONDS
        self.addCleanup(setattr, loop, "KILL_GRACE_SECONDS", real)
        proc, _ = self.launch("trap '' TERM; sleep 30 & wait")
        t0 = self._real_time.time()
        loop.kill_trial(proc)
        self.assertLess(self._real_time.time() - t0, 5)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(self.stopped()[0]["sigkill"])

    def test_the_group_is_waited_for_not_only_the_shell(self):
        """With a pipeline or `a && b` the shell is the process the
        driver holds, and it dies at once while its child is still
        cleaning up. Returning then let the RETRY launch a second trial
        beside the first."""
        proc, out = self.launch(
            "bash -c 'trap \"sleep 0.3; echo cleaned > OUT; exit 0\" TERM; "
            "sleep 30 & wait' | cat")
        loop.kill_trial(proc)
        self.assertTrue(out.exists(),
                        "kill_trial returned while the trial's child was "
                        "still cleaning up")

    def test_the_fake_clock_cannot_stall_the_grace_period(self):
        loop.time = FakeClock(step=0.0)
        proc, _ = self.launch("sleep 30")
        loop.kill_trial(proc)
        self.assertIsNotNone(proc.poll())


class TestKillGraceAcrossEnvironments(DriverCase):
    """Probed 2026-11-10 in a container whose PID 1 never reaps: a
    trial's dead children stay zombies, a zombie still answers signal
    0, and kill_trial() waited the whole grace period -- 30.0 s on a
    group in which nothing was running -- then logged a SIGKILL."""

    def zombie_group(self):
        """A leader plus one member of its group that will stay a
        zombie when killed, because its parent (this process) does not
        wait for it. Same session as the test, so the member may join
        the leader's group."""
        quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL)

        def reap(p):
            if p.poll() is None:
                p.kill()
            p.wait()
        leader = subprocess.Popen(["sleep", "300"], preexec_fn=os.setpgrp,
                                  **quiet)
        self.addCleanup(reap, leader)
        member = subprocess.Popen(
            ["sleep", "300"],
            preexec_fn=lambda: os.setpgid(0, leader.pid), **quiet)
        self.addCleanup(reap, member)
        self._real_time.sleep(0.2)
        return leader, member

    def test_a_group_of_zombies_is_not_waited_for(self):
        leader, member = self.zombie_group()
        t0 = self._real_time.time()
        loop.kill_trial(leader)                     # grace: 30 s
        took = self._real_time.time() - t0
        self.assertLess(took, 5, f"waited {took:.1f} s on dead processes")
        stopped = [e for e in self.events() if e["event"] == "trial_stopped"]
        self.assertFalse(stopped[0]["sigkill"])

    def test_group_alive_ignores_zombies(self):
        leader, member = self.zombie_group()
        pgid = leader.pid
        self.assertTrue(loop.group_alive(pgid))
        os.killpg(pgid, 9)
        leader.wait()
        self._real_time.sleep(0.2)                  # member: now a zombie
        self.assertFalse(loop.group_alive(pgid))

    def test_the_goal_sets_the_grace_period(self):
        """30 s is a default, not a law: a trial that needs longer to
        shut down says so once per loop, in goal.json."""
        self.assertEqual(loop.kill_grace({}), loop.KILL_GRACE_SECONDS)
        self.assertEqual(loop.kill_grace({"monitor": {"kill_grace_s": 120}}),
                         120)
        self.assertEqual(loop.kill_grace({"monitor": {"kill_grace_s": "x"}}),
                         loop.KILL_GRACE_SECONDS)
        proc = subprocess.Popen("trap '' TERM; sleep 30 & wait", shell=True,
                                executable="/bin/bash",
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._real_time.sleep(0.2)
        t0 = self._real_time.time()
        loop.kill_trial(proc, loop.kill_grace(
            {"monitor": {"kill_grace_s": 0.2}}))
        self.assertLess(self._real_time.time() - t0, 5)
        stopped = [e for e in self.events() if e["event"] == "trial_stopped"]
        self.assertTrue(stopped[0]["sigkill"])
        self.assertIn("0.2 s", stopped[0]["detail"])

    def test_a_grace_period_must_be_a_number(self):
        cfg = dict(VALID_GOAL,
                   monitor={"interval_min": 5, "kill_grace_s": "long"})
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            loop.validate_goal(cfg)
        self.assertIn("kill_grace_s", err.getvalue())
        loop.validate_goal(dict(VALID_GOAL,
                                monitor={"kill_grace_s": 90}))

