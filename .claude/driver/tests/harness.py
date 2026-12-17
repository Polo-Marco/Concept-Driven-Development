"""Shared plumbing for the driver's offline suite: the throwaway project
root every DriverCase builds and the stubs it restores, the hook's
verdict in-process, a goal world for chains. Not a test module."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent      # .claude/driver
TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
HOOK = HERE.parent / "hooks" / "enforce_authority.py"

import loop  # noqa: E402  (import after sys.path juggling)


def load_hook():
    """The hook as a module (it is not a package): its parser for unit
    tests, its run() for hook_verdict(). main() stays inert."""
    spec = importlib.util.spec_from_file_location("cdd_hook", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = load_hook()


def use_root(tmp: Path) -> None:
    """Rebind the driver's module-level paths onto a throwaway root."""
    loop.ROOT = tmp
    loop.GOAL_MD = tmp / "Goal.md"                      # 8.4.0-preview
    loop.EXPERIMENT = tmp / "Experiment.md"
    loop.STRATEGY = tmp / "strategy.json"
    loop.GSTATE = tmp / "goal-state.json"
    loop.FINDINGS = tmp / "Findings.md"
    loop.STATE = tmp / "loop-state.json"
    loop.LEDGER = tmp / "ledger.jsonl"
    loop.EVENTS = tmp / "events.jsonl"
    loop.VERDICT = tmp / "verdict.json"
    loop.APPROVALS = tmp / "approvals"
    loop.AGENTS = tmp / ".claude" / "agents"
    loop.SETTINGS = tmp / ".claude" / "settings.json"
    loop.NOTIFY = tmp / ".claude" / "driver" / "notify.sh"
    loop.MANIFEST = tmp / ".claude" / "driver" / "manifest.json"


GOAL_LEVEL = ("models", "effort")        # 8.4.0-preview: the human's keys


def md_contract(title: str, cfg: dict, prose: str = "") -> str:
    """A Goal.md / Experiment.md with one `## Contract` json block."""
    return (f"# {title}\n\n{prose}\n## Contract\n```json\n"
            f"{json.dumps(cfg, indent=2)}\n```\n")


DIRECTION = ("## From the direction to this experiment\n"
             "Direction: the test goal. Answers: U1. If the number "
             "reads green it is Known; if not, it is Ruled out.\n\n")


def write_contracts(root: Path, cfg: dict) -> None:
    """Split one old-style goal.json dict into Goal.md (models, effort,
    goal-level budgets) and Experiment.md (everything else)."""
    goal = {"goal": cfg.get("goal", "test goal"),
            "moves": {"none": "a toy goal of the suite"},
            "budgets": {"max_usd": 100, "max_experiments": 5},
            "models": dict(loop.DEFAULT_MODELS)}
    exp = {"answers": "U1", "builds_on": []}
    for k, v in cfg.items():
        if k in GOAL_LEVEL:
            goal[k] = v
        else:
            exp[k] = v
    (root / "Goal.md").write_text(md_contract("Goal", goal))
    (root / "Experiment.md").write_text(md_contract("Experiment", exp,
                                                     DIRECTION))


def install_machinery(tmp: Path, wired: bool = True) -> None:
    (tmp / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
    (tmp / ".claude" / "hooks").mkdir(parents=True, exist_ok=True)
    (tmp / ".claude" / "rules").mkdir(parents=True, exist_ok=True)
    for r in loop.ROLES:
        (tmp / ".claude" / "agents" / f"cdd-{r}.md").write_text(f"# {r}")
    # 8.2.2: the real hook, wired to block on failure -- machinery()
    # now runs it once and refuses a wiring that can fail open.
    shutil.copy(HOOK, tmp / ".claude" / "hooks" / "enforce_authority.py")
    (tmp / ".claude" / "rules" / "loop-protocol.md").write_text("#")
    hooks = {"hooks": {"PreToolUse": [{"hooks": [{"command":
             "python3 .claude/hooks/enforce_authority.py",
             "onFailure": "block"}]}]}} \
        if wired else {"hooks": {}}
    (tmp / ".claude" / "settings.json").write_text(json.dumps(hooks))


# Real time whose sleeps are capped at 50 ms: for a driver loop that
# polls a real process once a second.
FAST_REAL_TIME = types.SimpleNamespace(
    time=time.time, monotonic=time.monotonic,
    sleep=lambda s: time.sleep(min(s, 0.05)))


class FakeClock:
    """Deterministic replacement for the `time` module inside loop.py."""

    def __init__(self, start=1_000_000.0, step=0.0):
        self.t, self.step = start, step

    def time(self):
        return self.t

    def sleep(self, _sec):
        self.t += self.step


# A minimal contract validate_goal() accepts.
VALID_GOAL = {"type": "modify",
              "criteria": [{"metric": "a", "op": ">", "value": 1,
                            "source": "s", "probe": "ran it: a = 3"}],
              "budgets": {"max_usd": 1},
              "preflight": [{"name": "n", "run": "true"}],
              "models": {"planner": "claude-fable-5-1",
                         "generator": "claude-sonnet-5",
                         "evaluator": "claude-opus-5",
                         "strategist": "claude-opus-5-5"}}


class DriverCase(unittest.TestCase):
    @staticmethod
    def _drop_driver_locks():
        while loop._DRIVER_LOCK:
            os.close(loop._DRIVER_LOCK.pop())

    def setUp(self):
        # .resolve() restores the invariant loop.py:44 gives ROOT in
        # production. git reports worktree paths as realpaths, so an
        # unresolved root makes find_loop() compare /var/... against
        # /private/var/... on macOS -- a harness bug that reads as a
        # driver bug. Resolving in find_loop() instead would still need
        # the test to resolve, so it is two changes for none of the gain.
        self.tmp = Path(tempfile.mkdtemp(prefix="cdd-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._real_time = loop.time
        self.addCleanup(lambda: setattr(loop, "time", self._real_time))
        # Every stub a case installs is restored with it, or the suite
        # turns order-dependent.
        for _n in ("claude", "git_commit", "subprocess", "sh",
                   "require_cli", "flush_pregate",
                   "SESSION_RETRY_SECONDS", "NETWORK_PROBE_SECONDS",
                   "MAX_NETWORK_WAIT_MIN", "network_up", "DIE_HEAD",
                   "gpu_util"):
            self.addCleanup(setattr, loop, _n, getattr(loop, _n))
        # v8.1.13: the retry before a re-dispatch is a real 30s pause in
        # production and must be zero here -- set for EVERY case, not
        # only the ones about it, because any stub that returns
        # unparseable output now costs that pause twice.
        loop.SESSION_RETRY_SECONDS = 0
        # 8.3.3: a driver lock taken in a test is released with it.
        self.addCleanup(self._drop_driver_locks)
        # 8.3.2: the suite never reads the host's GPU.
        loop.gpu_util = lambda: None
        # v8.1.19: the suite is offline, so the connectivity wait is
        # zero by default (a stubbed 529 would otherwise probe the real
        # network and sleep for two hours); the B3 cases raise the cap
        # through goal.json and fake the clock.
        loop.NETWORK_PROBE_SECONDS = 0
        loop.MAX_NETWORK_WAIT_MIN = 0
        loop.network_up = lambda: False
        # the suite is offline by contract; TestAuthGate exercises
        # the real probe with a stubbed subprocess.
        loop.require_cli = lambda: None
        use_root(self.tmp)
        install_machinery(self.tmp)
        (self.tmp / "logs").mkdir(exist_ok=True)

    def iterate_state(self, **over):
        """A fresh `iterate`-phase loop state, as the driver has it after
        the plan gate. 8.1.21: this dict was pasted 23 times."""
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started_epoch": loop.time.time()}
        st.update(over)
        return st

    def write_goal(self, **over):
        cfg = {"goal": "test goal", "type": "modify",
               "criteria": [{"metric": "acc", "op": ">", "value": 0.0,
                             "source": "results/out.json",
                             "probe": "smoke: acc 0.31 on 10 samples"}],
               "budgets": {"max_iterations": 8, "max_usd": 10},
               "evaluation_cadence": "per-iteration",
               "monitor": {"interval_min": 1},
               "models": dict(loop.DEFAULT_MODELS)}
        cfg.update(over)
        write_contracts(self.tmp, cfg)
        return cfg

    def results(self, payload, path="results/out.json"):
        p = self.tmp / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(payload if isinstance(payload, str)
                     else json.dumps(payload))

    def events(self):
        if not loop.EVENTS.exists():
            return []
        return [json.loads(l) for l in
                loop.EVENTS.read_text().splitlines() if l.strip()]

    def ledger(self):
        if not loop.LEDGER.exists():
            return []
        return [json.loads(l) for l in
                loop.LEDGER.read_text().splitlines() if l.strip()]

    PASS = {"verdict": "PASS", "reason": "ok", "evidence": ["ran it"]}

    def script(self, verdicts=None, generator=None, says="done"):
        """loop.claude for a phase: the Generator calls generator(n) (its
        n-th dispatch; a str it returns is the session's output); the
        Evaluator writes the next of `verdicts` -- a dict, or a callable
        prompt -> dict or None (writes nothing); the last one repeats.
        Returns every (role, prompt)."""
        calls, seq = [], list(verdicts or [self.PASS])

        def fake(_st, role, prompt, *a, **k):
            calls.append((role, prompt))
            if role == "generator" and generator:
                out = generator(sum(r == "generator" for r, _ in calls))
                if isinstance(out, str):
                    return out
            if role == "evaluator":
                v = seq.pop(0) if len(seq) > 1 else seq[0]
                v = v(prompt) if callable(v) else v
                if v is not None:
                    loop.VERDICT.write_text(json.dumps(v))
            return says
        loop.claude = fake
        return calls

    def dies(self, fn, *args, **kw) -> str:
        """fn(*args) must exit; returns what it printed to stderr."""
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            fn(*args, **kw)
        return err.getvalue()

    def run_cmd(self, *args):
        """`loop.py <args>` in-process; returns what it printed."""
        argv, sys.argv = sys.argv, ["loop.py", *args]
        self.addCleanup(setattr, sys, "argv", argv)
        class Buf(io.StringIO):          # main() reconfigures stdout
            def reconfigure(self, **k):
                pass
        buf = Buf()
        real, sys.stdout = sys.stdout, buf
        try:
            loop.main()
        finally:
            sys.stdout = real
        return buf.getvalue()


PLAN = """# Plan

### Phase 1, Step 1: First ticket
**Boundary:** src/

### Phase 1, Step 2: Second ticket
**Boundary:** src/other/
"""


def hook_verdict(role, tool=None, tool_input=None, boundary="",
                 root="/repo", raw=None):
    """The hook's decision on one call, made in-process: "allow",
    "deny", "logged" or "crash(...)". `role=None` leaves CDD_ROLE unset
    (an interactive session); `raw` replaces the JSON envelope with
    these exact stdin bytes. A subprocess per call cost ~20 ms; the
    hook as a process is still run by TestHookAsAProcess."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CDD_")}
    env["CLAUDE_PROJECT_DIR"] = root
    if role is not None:
        env["CDD_ROLE"] = role
    if boundary is not None:
        env["CDD_BOUNDARY"] = boundary
    data = raw if raw is not None else json.dumps(
        {"tool_name": tool, "tool_input": tool_input})
    err = io.StringIO()
    hook.VIA, hook.CALL_SUMMARY = "", ""
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(sys, "stdin", io.StringIO(data)), \
            contextlib.redirect_stderr(err), \
            contextlib.redirect_stdout(io.StringIO()):
        try:
            hook.run([])
            code = 0
        except SystemExit as done:
            code = done.code or 0
        except Exception as exc:          # the process would exit 1
            return f"crash({type(exc).__name__})"
    if code == 2:
        return "deny"
    if code == 0:
        return "logged" if "CDD authority: LOGGED" in err.getvalue() \
            else "allow"
    return f"crash({code})"


class LiveRunCase(DriverCase):
    """A DriverCase in a real git repo, for tree_fingerprint()."""

    def setUp(self):
        super().setUp()
        (self.tmp / "Plan.md").write_text(PLAN)
        loop.time = FakeClock(step=0.0)     # trials never reach a poll
        loop.sh("git init -q .")
        loop.sh("git config user.name t")
        loop.sh("git config user.email t@t")
        loop.sh("git add -A")
        loop.sh("git commit -q -m base")
        loop.git_commit = lambda msg: "deadbee"

    def fresh_state(self, **over):
        st = {"phase": "iterate", "iteration": 0, "replans": 0,
              "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
              "started": "2026-07-31T02:26:06+00:00",
              "started_epoch": loop.time.time()}
        st.update(over)
        return st


OUTPUT_PLAN = """# Plan

### Phase 1, Step 1: Build the writer
**Output:** src/writer.py, results/out.json (the metrics file; read/write
of v1.0 data)
**Boundary:** src/, results/out.json
**Run Command:** python3 src/writer.py 2>&1 | tee logs/latest.log
"""


FINDINGS_START = """# Findings

## Known

## Ruled out

## Open
- U1 Is acc above zero on this toy? — source: discussion, 2026-12-01

## History
"""


class GoalWorld(DriverCase):
    """A goal, a Findings.md, and stubs for every role."""

    ACC = [0.2, 0.5]                     # what each experiment measures

    def setUp(self):
        super().setUp()
        loop.git_commit = lambda msg: "deadbee"
        loop.FINDINGS.write_text(FINDINGS_START)
        self.goal = {"goal": "raise acc", "human_effort": "inspect 2 files",
                     "moves": {"none": "a toy goal of the suite"},
                     "budgets": {"max_usd": 100, "max_experiments": 4},
                     "reached": [{"metric": "acc", "op": ">=", "value": 0.4,
                                  "source": "results/best.json"}],
                     "models": dict(loop.DEFAULT_MODELS)}
        loop.GOAL_MD.write_text(md_contract("Goal", self.goal))
        self.prompts = []
        self.script = {}                 # per-role overrides, lists of callables
        loop.claude = self.fake

    def n(self):
        return len((loop.load(loop.GSTATE, {}) or {}).get("experiments", []))

    def write_experiment(self, k, answers="U1", **over):
        c = {"goal": f"measure acc {k}", "type": "modify",
             "answers": answers, "builds_on": [],
             "criteria": [{"metric": "acc", "op": ">", "value": 0,
                           "probe": "by construction: no run writes 0",
                           "source": f"results/e{k}/out.json"}],
             "budgets": {"max_usd": 30, "max_iterations": 6},
             "evaluation_cadence": "per-iteration"}
        if answers == "new":
            c["question"] = f"what does experiment {k} measure?"
        c.update(over)
        loop.EXPERIMENT.write_text(md_contract(
            f"Experiment — {k}", c,
            "## From the direction to this experiment\nDirection: raise acc."
            f" Answers {answers}. If acc >= 0.4 the goal is reached; if not,"
            " this approach is ruled out and the next one is tried.\n\n"))

    def fake(self, st, role, prompt, *a, **k):
        self.prompts.append((role, prompt))
        custom = self.script.get(role)
        if custom:
            out = custom.pop(0)(st, prompt)
            if out is not None:
                return out
        if role == "strategist":
            self.write_experiment(self.n() + 1,
                                  "U1" if self.n() == 0 else "new")
        elif role == "planner":
            c = loop.read_contract(loop.EXPERIMENT)
            src = c["criteria"][0]["source"]
            (self.tmp / "Plan.md").write_text(
                "# Plan\n\n### Phase 1, Step 1: measure\n"
                f"**Output:** {src}\n**Boundary:** {src}\n")
        elif role == "generator":
            c = loop.read_contract(loop.EXPERIMENT)
            acc = self.ACC[min(self.n() - 1, len(self.ACC) - 1)]
            self.results({"metrics": {"acc": acc}}, c["criteria"][0]["source"])
            self.results({"metrics": {"acc": acc}}, "results/best.json")
        elif role == "evaluator":
            self.evaluator(st, prompt)
        return "done"

    def evaluator(self, st, prompt):
        (self.tmp / "Evaluation.md").write_text("audit\n")
        if prompt.startswith("Mode 1"):
            v = {"verdict": "OK"}
        elif prompt.startswith("Mode 4"):
            exp = (loop.load(loop.GSTATE, {}) or {})["experiments"][-1]
            v = {"verdict": "CLOSED", "summary": f"acc measured ({exp['n']})",
                 "findings": {"add": [{"section": "known",
                                       "text": f"acc in experiment {exp['n']}"}],
                              "answer": {"id": exp["answers"],
                                         "status": "answered",
                                         "how": "measured"}}}
        elif prompt.startswith("Mode 5"):
            v = {"verdict": "CONFIRM", "reason": "evidence holds"}
        elif prompt.startswith("Mode 6"):
            v = {"verdict": "REPORTED", "answer": "acc 0.5",
                 "conclusion_audit": "carried by results/best.json",
                 "samples": [{"path": "results/e2/out.json",
                              "why": "the number that decided it"}]}
        else:
            v = {"verdict": "PASS", "reason": "ok", "evidence": ["read it"]}
        loop.VERDICT.write_text(json.dumps(v))

    def run_goal(self):
        g = loop.read_contract(loop.GOAL_MD)
        gs = loop.load_gstate(g)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                loop.run_goal(g, gs)
            except SystemExit:
                pass
        return loop.load(loop.GSTATE, {})

    def kinds(self):
        out = []
        for d in [self.tmp] + list((self.tmp / "journal" / "raw").glob("*")):
            f = d / "events.jsonl"
            if f.exists():
                out += [json.loads(x)["event"] for x in
                        f.read_text().splitlines() if x.strip()]
        return out


def member(model, verdict, checked=(), evaluation=""):
    return {"model": model, "verdict": verdict, "evaluation": evaluation,
            "checked": list(checked)}

