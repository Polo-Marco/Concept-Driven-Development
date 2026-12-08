"""Trials: launch, exit codes, billing, stall, deadline, kill."""
import itertools
import json
import os
import subprocess
import types
from unittest import mock

from harness import DriverCase, FakeClock, PLAN, VALID_GOAL, loop


GPU_UTIL_REAL = loop.gpu_util          # DriverCase stubs it


class TrialCase(DriverCase):

    def setUp(self):
        super().setUp()
        loop.claude = lambda *a, **k: '{"status": "HEALTHY"}'

    def trial(self, fields, step=0.0, st=None, cfg=None, attempt=None,
              real_start=False):
        """run_trial() on `**Trial:** <fields>`; the fake clock advances
        `step` seconds per poll (0: it never reaches one)."""
        loop.time = FakeClock(start=self._real_time.time(), step=step) \
            if real_start else FakeClock(step=step)
        st = {"iteration": 1} if st is None else st
        cfg = cfg or self.write_goal(monitor={"interval_min": 1})
        args = ("T", "**Trial:** " + fields, st, cfg)
        return loop.run_trial(*args, *([attempt] if attempt else []))

    def kinds(self):
        return [e["event"] for e in self.events()]


class TestProfileFields(DriverCase):
    """The ticket fields a trial is read from: Monitor Profile,
    Deadline, GPUs, and the goal's kill grace."""

    def test_monitor_profile(self):
        self.assertEqual(loop.kill_signatures(
            "known: x\nkill_on: `CUDA error`, 'Traceback', nan_loss\n"
            "stall_min: 30"), ["CUDA error", "Traceback", "nan_loss"])
        self.assertEqual(loop.kill_signatures("stall_min: 30"), [])
        self.assertEqual(loop.stall_profile(
            "poll 10 min; stall_min: 45; writes: `results/`, logs/x.log"),
            (45, ["results/", "logs/x.log"]))
        self.assertEqual(loop.stall_profile("cuda_oom, nan_loss"), (None, []))
        # the one-line form task-ticket-format.md shows
        line = ("`kill_on: SWEEP-FATAL`; `stall_min: 5`; "
                "`writes: results/trial.json, results/sweep.json`.")
        self.assertEqual(loop.kill_signatures(line), ["SWEEP-FATAL"])
        self.assertEqual(loop.stall_profile(line),
                         (5, ["results/trial.json", "results/sweep.json"]))

    def test_deadline_sizes_the_poll(self):
        body = ("**Deadline:** 24 × 5.0 min × 1.5 = 180 min "
                "(source: logs/trial-3-1.log)\n")
        self.assertEqual(loop.deadline_minutes(body), 180.0)
        self.assertIsNone(loop.deadline_minutes("**Trial:** x\n"))
        cfg = {"monitor": {"interval_min": 10}}
        for deadline, want in ((None, 10), (180, 10), (1500, 50)):
            self.assertEqual(loop.monitor_interval_min(cfg, deadline), want)
        self.assertEqual(loop.monitor_interval_min({}, 1500), 50)

    def test_gpus_and_kill_grace(self):
        for body, n in (("**GPUs:** 4\n**Trial:** x", 4),
                        ("**GPUs:** 2 (A100)\n", 2), ("**Trial:** x", 1),
                        ("**GPUs:** 0", 0)):
            self.assertEqual(loop.gpu_count(body), n, body)
        for monitor, grace in (({}, loop.KILL_GRACE_SECONDS),
                               ({"kill_grace_s": 120}, 120),
                               ({"kill_grace_s": "x"},
                                loop.KILL_GRACE_SECONDS)):
            self.assertEqual(loop.kill_grace({"monitor": monitor}), grace)
        self.assertIn("kill_grace_s", self.dies(loop.validate_goal, dict(
            VALID_GOAL, monitor={"interval_min": 5, "kill_grace_s": "long"})))
        loop.validate_goal(dict(VALID_GOAL, monitor={"kill_grace_s": 90}))


class TestRunTrial(TrialCase):
    """What runs, under which shell, and what counts as completed."""

    def test_no_trial_field_is_a_noop(self):
        self.assertTrue(loop.run_trial("T", "no fields here",
                                       {"iteration": 1}, self.write_goal()))

    def test_the_exit_code_decides_completion(self):
        self.assertTrue(self.trial("true\n**Monitor Profile:** none"))
        self.assertNotIn("trial_failed", self.kinds())
        self.assertFalse(self.trial("exit 7\n**Monitor Profile:** none"))
        ev = [e for e in self.events() if e["event"] == "trial_failed"]
        self.assertIn("exited 7", ev[0]["detail"])
        # a crash before the first poll: no Monitor ran, the code decides
        calls = []
        loop.claude = lambda *a, **k: (calls.append(1)
                                       or '{"status": "HEALTHY"}')
        self.assertFalse(self.trial(
            "exit 1\n**Monitor Profile:** none",
            cfg=self.write_goal(monitor={"interval_min": 999})))
        self.assertEqual(calls, [])

    def test_the_field_is_the_command_not_markdown(self):
        out = self.tmp / "ran.txt"
        for value, ran in (
                ("`echo one > OUT`\n(the driver launches this; output goes "
                 "to `logs/trial-1.log`)", "one"),
                ("echo one > OUT\necho two >> OUT", "one\ntwo"),
                ("`echo `echo inner` > OUT`", "inner"),
                ("[[ -n ${BASH_VERSION:-} ]] && echo bash > OUT", "bash")):
            out.unlink(missing_ok=True)
            self.assertTrue(self.trial(value.replace("OUT", str(out))
                                       + "\n\n**Monitor Profile:** none"))
            self.assertEqual(out.read_text().strip(), ran, value)
        # backticks are stripped, not executed as a substitution
        self.trial("`echo touch pwned`\n**Monitor Profile:** none")
        self.assertFalse((self.tmp / "pwned").exists())

    def test_a_backticked_trial_reaches_popen_bare(self):
        seen, real = [], loop.subprocess

        class FakeProc:
            returncode = 0

            def poll(self):
                return 0
        loop.subprocess = types.SimpleNamespace(
            Popen=lambda cmd, **kw: (seen.append(cmd) or FakeProc()),
            STDOUT=real.STDOUT)
        self.assertTrue(self.trial("`python3 train.py --lr 0.1`\n"
                                   "**Monitor Profile:** none"))
        self.assertEqual(seen, ["python3 train.py --lr 0.1"])

    def test_each_attempt_writes_its_own_log(self):
        cfg = self.write_goal()
        self.trial("echo first attempt\n**Monitor Profile:** none",
                   cfg=cfg, attempt=1)
        self.trial("echo second attempt\n**Monitor Profile:** none",
                   cfg=cfg, attempt=2)
        logs = sorted(p.name for p in (self.tmp / "logs").glob("trial-*"))
        self.assertEqual(logs, ["trial-1-1.log", "trial-1-2.log"])
        self.assertIn("first attempt",
                      (self.tmp / "logs" / "trial-1-1.log").read_text())

    def test_the_generator_is_not_handed_a_trial_log_path(self):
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
        loop.phase_iterate(self.write_goal(), self.iterate_state())
        gen = [p for r, p in prompts if r == "generator"]
        self.assertTrue(gen)
        for p in gen:
            self.assertNotIn("logs/trial-", p)


class TestTrialBilling(TrialCase):
    """GPU-hours from the trial's start, times its GPUs, against the cap
    the goal file holds now; where the time went."""

    def test_gpu_hours_are_wall_since_start_times_gpus(self):
        st = {"iteration": 1}
        self.trial("sleep 0.2\n**GPUs:** 3\n**Monitor Profile:** none",
                   step=1800.0, st=st)
        # every poll is 0.5 wall-hours, billed from the start, x3
        self.assertGreater(st["gpu_hours"], 1.2)
        self.assertAlmostEqual(st["gpu_hours"] / 1.5,
                               round(st["gpu_hours"] / 1.5), places=6)

    def test_a_killed_trial_fails_and_is_still_billed(self):
        st = {"iteration": 2}
        self.assertFalse(self.trial(
            "echo CUDA out of memory; sleep 30\n"
            "**Monitor Profile:** kill_on: `CUDA out of memory`",
            step=600.0, st=st))
        self.assertIn("trial_killed", self.kinds())
        self.assertGreater(st["gpu_hours"], 0.0)

    def test_the_cap_is_read_from_the_file_during_the_trial(self):
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 1_000_000})
        cfg["budgets"]["max_gpu_hours"] = 0.01      # the dispatch-time copy
        self.assertTrue(self.trial("sleep 0.3\n**Monitor Profile:** cuda_oom",
                                   step=600.0, cfg=cfg, real_start=True))
        self.assertNotIn("escalate", self.kinds())
        self.assertEqual(cfg["budgets"]["max_gpu_hours"], 1_000_000)
        cfg = self.write_goal(monitor={"interval_min": 1},
                              budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 0.01})
        self.assertFalse(self.trial("sleep 0.3\n**Monitor Profile:** "
                                    "cuda_oom", step=600.0, cfg=cfg,
                                    real_start=True))
        esc = [e for e in self.events() if e["event"] == "escalate"]
        self.assertIn("budget", esc[0]["detail"])

    def test_a_trial_records_its_hours_and_gpu_utilisation(self):
        samples = itertools.chain([40.0, 80.0], itertools.repeat(60.0))
        loop.gpu_util = lambda: next(samples)
        st = {"iteration": 2}
        self.assertTrue(self.trial("sleep 0.3\n**GPUs:** 2\n**Monitor "
                                   "Profile:** x", step=30.0, st=st,
                                   cfg=self.write_goal(), attempt=1))
        self.assertGreater(st["trial_hours"], 0)
        self.assertAlmostEqual(st["gpu_hours"], 2 * st["trial_hours"],
                               places=2)
        self.assertGreaterEqual(st["gpu_util"]["n"], 2)
        done = [e for e in self.events() if e["event"] == "trial_done"]
        self.assertEqual(len(done), 1)
        self.assertIn("T attempt 1:", done[0]["detail"])
        self.assertIn("exit 0", done[0]["detail"])
        self.assertIn("GPU util mean", done[0]["detail"])
        self.assertGreater(done[0]["minutes"], 0)

    def test_no_gpu_means_no_samples_and_no_error(self):
        st = {"iteration": 1}
        self.trial("sleep 0.2\n**Monitor Profile:** x", step=30.0, st=st,
                   cfg=self.write_goal())
        self.assertNotIn("gpu_util", st)
        done = [e for e in self.events() if e["event"] == "trial_done"][0]
        self.assertIsNone(done["gpu_util"])
        with mock.patch.object(loop.shutil, "which", lambda _: "/x"), \
                mock.patch.object(loop.subprocess, "run", lambda *a, **k:
                                  types.SimpleNamespace(
                                      stdout="30\n[N/A]\n50\n")):
            self.assertEqual(GPU_UTIL_REAL(), 40.0)
        with mock.patch.object(loop.shutil, "which", lambda _: None):
            self.assertIsNone(GPU_UTIL_REAL())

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

    def test_the_record_counts_reviews_polls_and_trials(self):
        (self.tmp / "Plan.md").write_text(PLAN)
        cfg = self.write_goal(budgets={"max_iterations": 8, "max_usd": 10,
                                       "max_gpu_hours": 20})
        for s in ("HEALTHY", "HEALTHY", "INTERVENE", "HEALTHY"):
            loop.event("monitor", detail=s)
        loop.event("trial_done", detail="Phase 1, Step 1 attempt 1: 83 min "
                                        "wall, exit 0, Deadline 20 min",
                   minutes=83.0, exit=0)
        st = {"phase": "done", "iteration": 3, "replans": 1,
              "spent_usd": 1.0, "gpu_hours": 2.5, "review_rounds": 2,
              "review_log": ["replan #0 revision 0: REVISE -- first "
                             "review, uncounted",
                             "replan #0 revision 1: REVISE",
                             "replan #0 revision 2: OK"],
              "started": "2026-10-15T10:00:00+08:00",
              "started_epoch": loop.time.time()}
        text = loop.write_journal(cfg, st).read_text()
        for line in ("- gpu-hours: 2.50 / 20",
                     "- contract review: 3 round(s) bought, 2 of them "
                     "re-reviews after a REVISE (cap 6)",
                     "- trial checks: 4 poll(s) · 1 kill(s) on stall or "
                     "kill_on", "## Trials",
                     "83 min wall, exit 0, Deadline 20 min", "## Sign-off"):
            self.assertIn(line, text)


class TestStallAndDeadline(TrialCase):
    """The driver's clock decides a stall (log or `writes:` mtime vs
    stall_min); a Deadline warns once and never kills."""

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

    def stall_trial(self, profile):
        return self.trial("sleep 0.3\n**Monitor Profile:** " + profile,
                          step=600.0, real_start=True)

    def test_a_fresh_log_is_not_a_stall(self):
        # 10**9, not 10**7: the fake clock gains 600 s per poll, and a
        # fast machine spun past a +10**7 s stamp in ~16,700 polls
        self.stamp_log(-10 ** 9)                    # written "later"
        self.assertTrue(self.stall_trial("stall_min: 120"))
        self.assertNotIn("trial_killed", self.kinds())

    def test_without_stall_min_the_driver_never_kills_on_stall(self):
        self.stamp_log(10 ** 6)                      # silent for days
        self.assertTrue(self.stall_trial("cuda_oom only"))
        self.assertNotIn("trial_killed", self.kinds())

    def test_the_driver_raises_a_stall_the_monitor_missed(self):
        self.stamp_log(3 * 3600)
        self.assertFalse(self.stall_trial("stall_min: 30"))
        killed = [e for e in self.events() if e["event"] == "trial_killed"]
        self.assertIn("stall", killed[0]["detail"])

    def test_declared_writes_paths_count_as_progress(self):
        store = self.tmp / "store" / "ckpt"
        store.mkdir(parents=True)
        ckpt = store / "step-12.pt"
        ckpt.write_text("x")
        t = self._real_time.time() + 10 ** 9        # written "later"
        os.utime(ckpt, (t, t))
        self.stamp_log(3 * 3600)                    # the log went quiet
        self.assertTrue(self.stall_trial(
            "\n- stall_min: 30\n- writes: store/\n- noise: none"))

    def test_overrunning_the_deadline_warns_once_and_never_kills(self):
        self.assertTrue(self.trial(
            "sleep 0.3\n**Monitor Profile:** cuda_oom\n"
            "**Deadline:** 1 × 2 min × 1.5 = 3 min\n", step=600.0,
            real_start=True))
        warned = [e for e in self.events()
                  if e["event"] == "deadline_exceeded"]
        self.assertEqual(len(warned), 1, "warn once, not every poll")
        self.assertIn("Not a kill", warned[0]["detail"])
        self.assertNotIn("trial_killed", self.kinds())


class TestKill(TrialCase):
    """kill_trial(): the whole group, SIGTERM then SIGKILL after the
    grace, waiting for the group and not a zombie; never an orphan."""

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

    def gone(self, pid):
        self._real_time.sleep(0.3)
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    def test_a_kill_reaches_the_process_behind_the_shell(self):
        import time as real_time
        pid_file = self.tmp / "child.pid"

        class Clock(FakeClock):
            def sleep(self, _sec):
                for _ in range(100):      # let the child really start
                    if pid_file.exists() and pid_file.read_text():
                        break
                    real_time.sleep(0.02)
                self.t += self.step
        loop.time = Clock(step=60)
        # `true &&` forces a real shell: sh would exec a bare command
        body = ("**Trial:** true && python3 -c \""
                "import os, time, pathlib; "
                f"pathlib.Path(r'{pid_file}').write_text(str(os.getpid()));"
                " print('loss=nan', flush=True); time.sleep(30)\"\n"
                "**Monitor Profile:** kill_on: loss=nan")
        self.assertFalse(loop.run_trial("T", body, {"iteration": 1},
                                        self.write_goal(
                                            monitor={"interval_min": 1})))
        self.assertTrue(self.gone(int(pid_file.read_text())))

    def test_the_owner_ending_the_experiment_stops_its_trial(self):
        # preview.12: `loop.py end-experiment` during a trial
        pidfile = self.tmp / "trial.pid"
        real_time, case = self._real_time, self

        class Clock(FakeClock):
            def sleep(self, _sec):
                for _ in range(300):
                    if pidfile.exists() and pidfile.read_text().strip():
                        break
                    real_time.sleep(0.01)
                loop.APPROVALS.mkdir(exist_ok=True)
                loop.end_flag().write_text("the roster changed\n")
                self.t += self.step
        loop.time = Clock(step=60)
        try:
            with self.assertRaises(SystemExit):
                loop.run_trial("T", f"**Trial:** echo $$ > {pidfile}; "
                               f"sleep 30\n**Monitor Profile:** none",
                               {"iteration": 1},
                               self.write_goal(monitor={"interval_min": 1}))
            self.assertTrue(self.gone(int(pidfile.read_text())))
            esc = [e for e in self.events() if e["event"] == "escalate"]
            self.assertEqual(esc[-1]["detail"],
                             "ended by the owner: the roster changed")
        finally:
            if pidfile.exists() and pidfile.read_text().strip():
                try:
                    os.killpg(int(pidfile.read_text()), 9)
                except (ProcessLookupError, PermissionError):
                    pass

    def test_an_exception_while_polling_still_kills_the_trial(self):
        pidfile = self.tmp / "trial.pid"

        def blows_up():
            for _ in range(300):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                self._real_time.sleep(0.01)
            raise RuntimeError("the poll path blew up")
        loop.gpu_util = blows_up
        try:
            with self.assertRaises(RuntimeError):
                self.trial(f"echo $$ > {pidfile}; sleep 30\n"
                           f"**Monitor Profile:** none", step=600.0)
            self.assertTrue(self.gone(int(pidfile.read_text())))
        finally:
            if pidfile.exists() and pidfile.read_text().strip():
                try:
                    os.killpg(int(pidfile.read_text()), 9)
                except (ProcessLookupError, PermissionError):
                    pass

    def test_a_trial_that_handles_sigterm_cleans_up(self):
        proc, out = self.launch(
            "trap 'echo cleaned > OUT; exit 0' TERM; sleep 30 & wait")
        loop.kill_trial(proc)
        self.assertEqual(out.read_text().strip(), "cleaned")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(self.stopped()[0]["sigkill"])

    def test_one_that_ignores_sigterm_is_killed_after_the_grace(self):
        proc, _ = self.launch("trap '' TERM; sleep 30 & wait")
        t0 = self._real_time.time()
        loop.kill_trial(proc, loop.kill_grace(
            {"monitor": {"kill_grace_s": 0.2}}))
        self.assertLess(self._real_time.time() - t0, 5)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(self.stopped()[0]["sigkill"])
        self.assertIn("0.2 s", self.stopped()[0]["detail"])

    def test_the_group_is_waited_for_not_only_the_shell(self):
        proc, out = self.launch(
            "bash -c 'trap \"sleep 0.3; echo cleaned > OUT; exit 0\" TERM; "
            "sleep 30 & wait' | cat")
        loop.kill_trial(proc)
        self.assertTrue(out.exists(), "kill_trial returned while the "
                                      "trial's child was still cleaning up")

    def test_the_fake_clock_cannot_stall_the_grace_period(self):
        loop.time = FakeClock(step=0.0)
        proc, _ = self.launch("sleep 30")
        loop.kill_trial(proc)
        self.assertIsNotNone(proc.poll())

    def zombie_group(self):
        """A leader plus a member of its group that stays a zombie when
        killed, because its parent (this process) does not wait."""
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
        self.assertTrue(loop.group_alive(leader.pid))
        t0 = self._real_time.time()
        loop.kill_trial(leader)                     # grace: 30 s
        took = self._real_time.time() - t0
        self.assertLess(took, 5, f"waited {took:.1f} s on dead processes")
        self.assertFalse(self.stopped()[0]["sigkill"])
        self.assertFalse(loop.group_alive(leader.pid))


class TestTrialFailingTwiceIsAdjudicated(DriverCase):
    """Two identical deaths go to adjudication, not to a third launch."""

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
        self.assertEqual([r["verdict"] for r in self.ledger()],
                         ["RETRY", "ESCALATE"])
        ev = [e for e in self.events() if e["event"] == "stop_adjudicated"]
        self.assertIn("(trial)", ev[0]["detail"])

    def test_an_adjudicated_replan_takes_the_replan_route(self):
        loop.flush_pregate = lambda what: ""
        launches = []                       # two deaths, then it runs
        loop.run_trial = lambda *a, **k: (launches.append(1) or
                                          len(launches) > 2)
        st, _ = self.drive({"verdict": "REPLAN",
                            "reason": "the config needs a smaller batch"})
        self.assertIn("replan", [e["event"] for e in self.events()])
        self.assertEqual(st["replans"], 1)
        self.assertEqual([r["verdict"] for r in self.ledger()][:2],
                         ["RETRY", "REPLAN"])
