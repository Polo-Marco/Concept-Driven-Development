"""The PreToolUse hook: who may write what, by any tool."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import (
    HERE, HOOK, HookCaller, TESTS, hook, load_hook, loop, md_contract)


class TestHook(HookCaller, unittest.TestCase):
    """Offline coverage of the authority hook: exhaustive rather than
    end-to-end, and it needs no `claude` login. The manual walkthrough it
    replaces lived in a draft INSTALL.md that never shipped."""

    def test_interactive_session_unrestricted(self):
        self.assertEqual(self.call("", "Write",
                                   {"file_path": "/repo/Concept.md"}),
                         self.ALLOW)

    def test_git_writes_denied_for_every_role(self):
        for role in ("strategist", "planner", "generator", "evaluator"):
            for cmd in ("git commit -m x", "git add -A", "git push",
                        "git worktree add ../x", "git reset --hard"):
                self.assertEqual(self.call(role, "Bash", {"command": cmd}),
                                 self.DENY, f"{role}: {cmd}")

    def test_read_only_git_allowed(self):
        for cmd in ("git status", "git log --oneline", "git diff HEAD"):
            self.assertEqual(self.call("generator", "Bash",
                                       {"command": cmd}), self.ALLOW, cmd)

    def test_goal_files_protected_from_all_roles(self):
        for role in ("planner", "generator", "evaluator"):
            for f in ("goal.json", "Goal.md", "ledger.jsonl",
                      "loop-state.json", "events.jsonl"):
                self.assertEqual(self.call(role, "Write",
                                           {"file_path": f"/repo/{f}"}),
                                 self.DENY, f"{role}: {f}")

    def test_generator_denied_core_files(self):
        for f in ("Concept.md", "Architecture.md", "README.md", "Plan.md",
                  "CLAUDE.md", "skills/mode-loop/SKILL.md",
                  "docs/api.md"):
            self.assertEqual(self.call("generator", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_generator_boundary(self):
        self.assertEqual(self.call("generator", "Write",
                                   {"file_path": "/repo/src/foo/a.py"},
                                   boundary="src/foo/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Write",
                                   {"file_path": "/repo/src/bar/a.py"},
                                   boundary="src/foo/"), self.DENY)

    def test_evaluator_writes_only_its_two_files(self):
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/Evaluation.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/verdict.json"}),
                         self.ALLOW)
        self.assertEqual(self.call("evaluator", "Write",
                                   {"file_path": "/repo/src/a.py"}),
                         self.DENY)

    def test_monitor_writes_nothing(self):
        self.assertEqual(self.call("monitor", "Write",
                                   {"file_path": "/repo/logs/x.log"}),
                         self.DENY)

    def test_planner_denied_src_and_docs(self):
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/src/a.py"}),
                         self.DENY)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/docs/api.md"}),
                         self.DENY)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/docs/DEVIATIONS.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("planner", "Write",
                                   {"file_path": "/repo/Architecture.md"}),
                         self.ALLOW)


class TestHookBashWrites(HookCaller, unittest.TestCase):
    """The Bash branch (v8.1). Before this, core files and ticket
    Boundaries were unguarded on the shell path: `echo x >
    Architecture.md` was allowed for every role, so the authority matrix
    was enforcement for Write and prose for Bash."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- core files ---------------------------------------------------

    def test_redirect_to_core_file_denied(self):
        for cmd in ("echo hi > Architecture.md",
                    "echo hi >> Concept.md",
                    "cat x > README.md",
                    "echo x > Plan.md",
                    "echo x > CLAUDE.md",
                    "echo x > skills/mode-loop/SKILL.md"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)

    def test_sed_inplace_on_core_denied(self):
        self.assertEqual(self.bash("generator",
                                   "sed -i 's/a/b/' Plan.md"), self.DENY)
        self.assertEqual(self.bash("generator",
                                   "sed -i.bak 's/a/b/' Architecture.md"),
                         self.DENY)

    def test_cp_mv_rm_dd_to_core_denied(self):
        for cmd in ("cp template.md README.md",
                    "mv notes.md Concept.md",
                    "rm Concept.md",
                    "rm -f Architecture.md",
                    "dd if=/dev/zero of=Architecture.md",
                    "truncate -s 0 Plan.md",
                    "tee Architecture.md < x"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)

    def test_reading_core_files_still_allowed(self):
        for cmd in ("cat Architecture.md",
                    "grep -n foo Concept.md",
                    "head -20 Plan.md",
                    "git log --oneline",
                    "git diff HEAD -- Architecture.md"):
            self.assertEqual(self.bash("generator", cmd), self.ALLOW, cmd)

    # ---- ticket boundary ---------------------------------------------

    def test_shell_write_inside_boundary_allowed(self):
        self.assertEqual(self.bash("generator", "echo x > src/foo/a.py",
                                   boundary="src/foo/"), self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "mv src/foo/a.py src/foo/b.py",
                                   boundary="src/foo/"), self.ALLOW)

    def test_shell_write_outside_boundary_is_logged(self):
        # 8.4.0-preview S3: was DENY; the parse is unchanged.
        self.assertEqual(self.bash("generator", "echo x > src/bar/a.py",
                                   boundary="src/foo/"), self.LOGGED)
        self.assertEqual(self.bash("generator",
                                   "sed -i 's/a/b/' src/bar/a.py",
                                   boundary="src/foo/"), self.LOGGED)

    # ---- logs/ must stay writable for every role --------------------

    def test_run_command_tee_to_logs_allowed(self):
        """Every ticket's Run Command tees to logs/latest.log, and the
        Evaluator is REQUIRED to execute it. Blocking logs/ would make
        the Evaluator unable to do its job."""
        cmd = "pytest tests/ -v 2>&1 | tee logs/latest.log"
        for role in ("generator", "evaluator", "planner"):
            self.assertEqual(self.bash(role, cmd, boundary="src/foo/"),
                             self.ALLOW, role)

    def test_monitor_still_writes_nothing(self):
        self.assertEqual(self.bash("monitor", "echo x > logs/a.log"),
                         self.DENY)
        self.assertEqual(self.bash("monitor", "echo x > anything.txt"),
                         self.DENY)

    # ---- role parity with the Write branch --------------------------

    def test_evaluator_shell_write_is_logged(self):
        self.assertEqual(self.bash("evaluator", "echo hello > notes.txt"),
                         self.LOGGED)
        self.assertEqual(self.bash("evaluator", "echo x > Evaluation.md"),
                         self.ALLOW)

    def test_planner_shell_write_to_src_is_logged(self):
        self.assertEqual(self.bash("planner", "echo x > src/a.py"),
                         self.LOGGED)
        self.assertEqual(self.bash("planner", "echo x > docs/api.md"),
                         self.DENY)
        self.assertEqual(self.bash("planner",
                                   "echo x >> docs/DEVIATIONS.md"),
                         self.ALLOW)

    def test_goal_files_denied_on_shell_path(self):
        for role in ("planner", "generator", "evaluator"):
            for cmd in ("echo x > goal.json", "sed -i s/a/b/ Goal.md",
                        "rm ledger.jsonl", "echo x >> events.jsonl"):
                self.assertEqual(self.bash(role, cmd), self.DENY,
                                 f"{role}: {cmd}")

    # ---- outside the repo is the VM's problem ------------------------

    def test_writes_outside_repo_allowed(self):
        """The Evaluator is told to reconstruct prior states in /tmp."""
        for cmd in ("echo x > /tmp/scratch.json",
                    "cat foo > /dev/null",
                    "mkdir -p /tmp/cdd && echo y > /tmp/cdd/a"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_interactive_session_unaffected(self):
        self.assertEqual(self.bash("", "echo x > Architecture.md"),
                         self.ALLOW)

    # ---- v8.1.9: reading a protected file is not writing it ----------

    def test_reading_a_goal_file_with_stderr_redirect_allowed(self):
        """The loose net matched `>` ANYWHERE in a command that merely
        NAMED a protected file, so the `>` of `2>&1` read as a write to
        goal.json. On 2026-08-02 that killed a read-only Evaluator audit
        mid-loop; the loop paid for a whole extra session to re-run it
        (journal/from-aibench-retro-20260802.md)."""
        for cmd in ("cat goal.json 2>&1",
                    "python3 -c 'import json' 2>&1 | head",
                    "jq . goal.json 2>&1 | tail -5",
                    "grep -c x ledger.jsonl 2>&1"):
            for role in ("planner", "generator", "evaluator"):
                self.assertEqual(self.bash(role, cmd), self.ALLOW,
                                 f"{role}: {cmd}")

    def test_naming_a_goal_file_while_teeing_elsewhere_allowed(self):
        """Co-occurrence is not a target. A perfectly legal Run Command
        that passes the goal as an argument and tees to logs/ was denied
        for every role, because `goal.json` and `tee` both appeared
        somewhere in the string. The test is per shell segment now."""
        cmd = ("python3 scripts/run.py --goal goal.json 2>&1 "
               "| tee logs/latest.log")
        for role in ("generator", "evaluator", "planner"):
            self.assertEqual(self.bash(role, cmd, boundary="src/foo/"),
                             self.ALLOW, role)

    def test_narrowing_did_not_open_the_write_paths(self):
        """The reason the above is safe: the precise scan denies by
        TARGET, and it is strictly better at it than co-occurrence was."""
        for cmd in ("echo x > goal.json", "echo x >> goal.json",
                    "tee goal.json < a", "cp a goal.json",
                    "mv a Goal.md", "rm -f loop-state.json",
                    "sed -i s/a/b/ ledger.jsonl",
                    "echo x > Findings.md", "echo x > journal/a.md",
                    "echo x > Experiment.md"):
            self.assertEqual(self.bash("generator", cmd), self.DENY, cmd)
        # brace expansion writes goal.json.bak, not goal.json: logged
        self.assertEqual(self.bash("generator", "cp goal.json{,.bak}"),
                         self.LOGGED)

    def test_denial_is_logged_where_the_driver_can_see_it(self):
        """v8.1.9: a denial used to exist only on the agent's stderr, so
        a false positive cost a transcript dig to find. One line per
        denial in logs/denials.log; the driver turns the count into an
        event."""
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "", "CLAUDE_PROJECT_DIR": d}
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                input=json.dumps({"tool_name": "Bash",
                                  "tool_input":
                                  {"command": "echo x > Architecture.md"}}),
                capture_output=True)
            self.assertEqual(r.returncode, self.DENY)
            logged = (Path(d) / "logs" / "denials.log").read_text()
            self.assertIn("generator", logged)
            self.assertIn("architecture.md", logged.lower())
            self.assertIn("echo x > Architecture.md", logged)

    # ---- documented gap: this MUST stay allowed knowingly -----------

    def test_interpreter_escape_is_a_known_gap(self):
        """Pinned deliberately. A shell is Turing-complete and a pattern
        matcher is not; adversarial containment is the VM + worktree, not
        this hook (see the hook's module docstring). If someone makes
        this DENY, they have started writing a shell parser — read the
        docstring before changing this test."""
        self.assertEqual(
            self.bash("generator",
                      "python3 -c \"open('Architecture.md','w').write('x')\""),
            self.ALLOW)


class TestBoundaryParsing(unittest.TestCase):
    """The 2026-07-30 toy loop escalated on its first ticket: every
    Write the Generator attempted was denied as a Boundary breach,
    including the files its own ticket named.

    The Planner writes the field as markdown -- ``**Boundary:**
    `src/wordfreq/counter.py`, ...`` -- and loop.py passes it through
    verbatim as CDD_BOUNDARY, so every entry arrived backticked and none
    of the comparisons in in_boundary() could ever match. A non-empty
    Boundary that matches nothing is a silent global write ban that
    reports itself as a breach. 112 green tests missed it because no
    case ever fed a Boundary that looked like what a Planner writes.
    """

    def parse(self, value: str) -> list:
        prev = os.environ.get("CDD_BOUNDARY", "")
        os.environ["CDD_BOUNDARY"] = value
        self.addCleanup(os.environ.__setitem__, "CDD_BOUNDARY", prev)
        return hook.boundary_env()

    def test_backticked_entries_parse_to_bare_paths(self):
        self.assertEqual(
            self.parse("`src/wordfreq/counter.py`, `tests/test_cli.py`"),
            ["src/wordfreq/counter.py", "tests/test_cli.py"])

    def test_quoted_entries_parse_to_bare_paths(self):
        self.assertEqual(self.parse("\"src/a.py\", 'tests/b.py'"),
                         ["src/a.py", "tests/b.py"])

    def test_padding_inside_and_outside_the_markup(self):
        self.assertEqual(self.parse("  ` src/a.py ` ,\n`tests/`  "),
                         ["src/a.py", "tests/"])

    def test_plain_entries_are_unchanged(self):
        self.assertEqual(self.parse("src/a.py, tests/"),
                         ["src/a.py", "tests/"])

    def test_a_backticked_boundary_admits_its_own_files(self):
        b = self.parse("`src/wordfreq/counter.py`, `tests/test_cli.py`")
        for f in ("src/wordfreq/counter.py", "tests/test_cli.py"):
            self.assertIsNone(hook.check_write("generator", f, b), f)

    def test_tolerance_is_not_a_pass_all(self):
        """The failure mode of a sloppy fix: strip the markup so widely
        that the Boundary stops constraining anything."""
        b = self.parse("`src/wordfreq/counter.py`")
        self.assertIsNotNone(
            hook.check_write("generator", "src/other/thing.py", b))
        self.assertIsNotNone(hook.check_write("generator", "src", b))

    def test_core_files_stay_denied_inside_a_wide_boundary(self):
        b = self.parse("`src/`, `Architecture.md`")
        self.assertIsNotNone(
            hook.check_write("generator", "architecture.md", b))
        self.assertIsNone(hook.check_write("generator", "src/a.py", b))


class TestHookMarkdownBoundaryEndToEnd(HookCaller, unittest.TestCase):
    """The same three verdicts through the real process, on the exact
    call that escalated the toy loop."""

    MD = "`src/wordfreq/counter.py`, `tests/test_cli.py`"

    def test_the_escalating_write_is_allowed(self):
        self.assertEqual(
            self.call("generator", "Write",
                      {"file_path": "src/wordfreq/counter.py"},
                      boundary=self.MD), self.ALLOW)

    def test_a_breach_is_still_denied(self):
        self.assertEqual(
            self.call("generator", "Write",
                      {"file_path": "src/other/thing.py"},
                      boundary=self.MD), self.DENY)

    def test_shell_writes_share_the_parse(self):
        """bash_write_targets() and Write/Edit both route through
        check_write, so the fix must reach the shell path too."""
        self.assertEqual(
            self.call("generator", "Bash",
                      {"command": "echo x > src/wordfreq/counter.py"},
                      boundary=self.MD), self.ALLOW)
        self.assertEqual(
            self.call("generator", "Bash",
                      {"command": "echo x > src/other/thing.py"},
                      boundary=self.MD), self.LOGGED)


class TestHookPlannerNestedClaudeMd(HookCaller, unittest.TestCase):
    """phase-authority.md grants the Planner Read/Write/CREATE on nested
    CLAUDE.md, but the blanket src//tests/ denial made it unreachable --
    the hook contradicting the matrix it exists to enforce."""

    def test_planner_may_create_nested_claude_md(self):
        for f in ("src/eval/adapters/CLAUDE.md", "tests/unit/CLAUDE.md"):
            self.assertEqual(self.call("planner", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.ALLOW, f)

    def test_planner_still_denied_real_code(self):
        for f in ("src/eval/adapters/api.py", "tests/unit/test_api.py",
                  "src/notclaude.md"):
            self.assertEqual(self.call("planner", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_exemption_is_planner_only(self):
        for role in ("generator", "evaluator", "monitor"):
            self.assertEqual(self.call(role, "Write",
                                       {"file_path":
                                        "/repo/src/eval/CLAUDE.md"},
                                       boundary="src/"),
                             self.DENY, role)

    def test_exemption_holds_on_the_bash_path_too(self):
        self.assertEqual(
            self.call("planner", "Bash",
                      {"command": "echo x > src/eval/CLAUDE.md"}),
            self.ALLOW)
        self.assertEqual(
            self.call("planner", "Bash",
                      {"command": "echo x > src/eval/api.py"}),
            self.LOGGED)


class TestHookArrowIsNotARedirect(HookCaller, unittest.TestCase):
    """v8.1.7: the shell-write scanner read the `>` of a Python return
    annotation as a redirect, denying `def f(x: str) -> int:` and naming
    `int:` as the write target. Failing CLOSED on legal work is strictly
    worse than the documented heredoc blind spot, which only fails open
    -- and it is what pushed the 2026-07-31 Evaluator into editing its
    repro copies instead of stopping."""

    def test_return_annotations_are_not_write_targets(self):
        hook = load_hook()
        for cmd in ("def f(x: str) -> int:",
                    "    def run_tests(self) -> dict:",
                    "python3 -c 'lambda a -> b'"):
            self.assertEqual(hook.bash_write_targets(cmd), [], cmd)

    def test_real_redirects_still_resolve(self):
        hook = load_hook()
        self.assertEqual(hook.bash_write_targets("echo x > Plan.md"),
                         ["Plan.md"])
        self.assertEqual(hook.bash_write_targets("cat a >> b.txt"),
                         ["b.txt"])
        self.assertEqual(hook.bash_write_targets("pytest -q 2> err.txt"),
                         ["err.txt"])
        self.assertEqual(
            hook.bash_write_targets("pytest 2>&1 | tee logs/run.log"),
            ["logs/run.log"])


class TestHookFalsePositivesFromAibench(HookCaller, unittest.TestCase):
    """Every case here denied a READ-ONLY action during loops 1-8 of the
    aibench deployment (2026-08-02 .. 2026-08-18). That retro measured
    the class: 8 of 19 escalations, 42% of every reason the loop stopped,
    and most killed an Evaluator mid-audit -- so the loop paid for the
    session twice (journal/from-aibench-retro-20260818.md, failure class
    1; patches in journal/hotfixes/).

    The fixes were written one live loop at a time and NONE of them
    shipped with a test, which is why the class kept recurring after two
    of them had already landed. Each test below pins the false positive
    that was fixed AND the real denial next to it, because every one of
    these fixes narrows a net that is load-bearing.
    """

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- 3d2271e: redirect syntax read as a write TARGET -------------

    def test_bare_redirect_token_is_not_a_write_target(self):
        """`tee logs/latest.log > /dev/null` -- a ticket's mandated Run
        Command -- handed the bare `>` to the role decision as a file
        named '>'."""
        for cmd in ("pytest -q | tee logs/latest.log > /dev/null",
                    "echo hi | tee logs/a.log >/dev/null 2>&1"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_dev_null_is_never_a_target(self):
        self.assertNotIn("/dev/null",
                         hook.bash_write_targets("rm -f x > /dev/null"))

    # ---- 2c51532: `>=` and heredoc bodies ---------------------------

    def test_ge_comparison_is_not_a_redirect(self):
        """A read-only Evaluator heredoc doing `if s['reward'] >= 1` was
        denied as a shell write to '=1'."""
        self.assertEqual(hook.bash_write_targets("if s['reward'] >= 1:"),
                         [])
        self.assertEqual(
            self.bash("evaluator", "awk '$2 >= 1 {print}' logs/a.log"),
            self.ALLOW)

    def test_heredoc_body_is_data_not_shell(self):
        """The docstring has always declared heredocs out of scope --
        fail OPEN. Scanning their lines made them fail CLOSED instead:
        the code contradicting its own contract."""
        cmd = ("python3 - <<'PY'\n"
               "open('Architecture.md').read()\n"
               "x = 1 > 0\n"
               "PY")
        self.assertEqual(hook.bash_write_targets(cmd), [])

    # ---- be7fe1b: a quoted `>` is literal ---------------------------

    def test_quoted_span_holds_no_redirect(self):
        """`git show --format='%an <%ae>%n...'` denied a read-only
        Evaluator as a write to '%n%ad%n%s%n'."""
        self.assertEqual(
            self.bash("evaluator",
                      "git show -s --format='%an <%ae>%n%ad' HEAD"),
            self.ALLOW)

    def test_a_quoted_write_target_is_still_caught(self):
        """The blanking is scoped to spans that CONTAIN shell
        metacharacters, so quoting a target does not launder it."""
        self.assertEqual(self.bash("generator", "tee 'Plan.md' < a"),
                         self.DENY)

    # ---- 975a946: the git net spanned LINES -------------------------

    def test_git_net_does_not_span_lines(self):
        """A read-only `git log` on one line and a bare `add` anywhere
        later in the same multi-line Bash batch matched as one command.
        Nine denials and a killed audit at loop 6, ticket 1."""
        self.assertEqual(
            self.bash("evaluator",
                      "git log --oneline -3\n"
                      "echo 'now add up the rows'\n"
                      "wc -l results/*.json"),
            self.ALLOW)

    def test_git_writes_still_denied_after_the_narrowing(self):
        for cmd in ("git commit -m x", "git add -A", "git  checkout main",
                    "cd /tmp && git push", "git tag v1.0",
                    "git stash", "git worktree add ../x"):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    # ---- e7cd02b / 8cd5a8b: listing forms, redirect or not ----------

    def test_git_listing_forms_are_reads(self):
        for cmd in ("git tag", "git tag -l", "git tag -l 'v8.*'",
                    "git tag -n1", "git stash list", "git stash show",
                    "git worktree list", "git worktree list 2>&1",
                    "git tag | head -5"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    # ---- v8.1.14: a quoted span is not a command --------------------

    def test_echo_label_naming_git_is_not_a_git_command(self):
        """The exact command that killed contract review round 3 of
        aibench loop 11 (2026-08-19 06:17). Every part of it is
        read-only; the real `git worktree list` is scrubbed by
        GIT_READONLY and the ECHO LABEL next to it was not."""
        self.assertEqual(
            self.bash("evaluator",
                      'ls && echo "--- results/repro ---" '
                      '&& ls -la results/repro 2>&1 | head '
                      '&& echo "--- git worktree ---" '
                      '&& git worktree list && pwd'),
            self.ALLOW)

    def test_a_quoted_git_write_as_an_argument_is_data(self):
        """Same class, other shapes: grepping a log for a git command,
        and a heading in single quotes."""
        for cmd in ('grep -c "git commit" logs/driver.log',
                    "echo '--- git add ---'",
                    'printf "%s\n" "git push origin main"'):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_a_real_git_write_with_a_quoted_argument_is_still_denied(self):
        """Blanking quoted spans must not blank the command itself."""
        for cmd in ('git commit -m "wip: something"',
                    "git commit -m 'wip'",
                    'git checkout -b "loop/x"'):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    def test_interpreter_escape_in_quotes_is_knowingly_out_of_scope(self):
        """ASSERTS A HOLE, so it is visible rather than discovered.

        `sh -c "git push"` executes its quoted argument, so blanking
        quoted spans fails OPEN on it. That is an interpreter escape --
        out of scope by the module docstring exactly like `python3 -c`
        -- and adversarial containment is the VM plus the worktree
        (loop-protocol.md #3). If this test ever needs to flip, the fix
        is to confine the process, not to grow a shell parser here."""
        self.assertEqual(self.bash("evaluator", 'sh -c "git push"'),
                         self.ALLOW)

    # ---- 2bac8fd: redirects are not positional arguments ------------

    def test_redirect_is_not_a_copy_destination(self):
        """`cp -a a.log /tmp/b.log 2>/dev/null` handed `2>/dev/null` to
        the trailing-argument rule as its destination."""
        self.assertEqual(
            self.bash("evaluator", "cp -a logs/a.log /tmp/b.log 2>/dev/null"),
            self.ALLOW)

    def test_stripping_redirects_did_not_leak_the_real_target(self):
        """The same bug LEAKED in the other direction: in `cp a.txt
        Architecture.md > /dev/null` the trailing argument was
        `/dev/null`, so the write to a core file was never decided."""
        self.assertEqual(
            self.bash("generator", "cp a.txt Architecture.md > /dev/null"),
            self.DENY)


class TestHookScratchCarveOut(unittest.TestCase):
    """dc16955 (hook hunk): `Write: /tmp/...` was denied while the same
    write through the shell was allowed -- a rule that depends on which
    tool you reach for is not a rule. It stopped a provenance audit on
    the very iteration where five criteria first went green, because
    cdd-evaluator.md REQUIRES reconstructing prior states in /tmp.

    The two v8.1.11 corrections are pinned here: the carve-out is
    decided on the RESOLVED path (the reviewing Evaluator's own
    non-blocking finding F3), and it is two-sided, so a project rooted
    in /tmp is not one big exemption.
    """

    def call(self, role, path, root):
        # 8.2.3: an empty Boundary admits nothing, so the ticket here
        # names `src/` -- what these cases mean by "an ordinary file".
        env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": root}
        return subprocess.run(
            [sys.executable, str(HOOK)], env=env, text=True,
            input=json.dumps({"tool_name": "Write",
                              "tool_input": {"file_path": path,
                                             "content": "x"}}),
            capture_output=True).returncode

    def test_tmp_scratch_allowed_for_every_role(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            for role in ("evaluator", "generator", "planner"):
                self.assertEqual(
                    self.call(role, "/tmp/evaluator_recheck.py", d), 0, role)

    def test_symlink_out_of_tmp_is_decided_on_the_target(self):
        """F3, filed by the Evaluator that reviewed the carve-out:
        `abspath` follows nothing, so /tmp/x -> <repo>/Architecture.md
        read as scratch and was permitted."""
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            (Path(d) / "Architecture.md").write_text("# arch\n")
            link = Path(tempfile.mkdtemp()) / "sneaky"
            link.symlink_to(Path(d) / "Architecture.md")
            self.addCleanup(shutil.rmtree, link.parent, ignore_errors=True)
            self.assertEqual(self.call("generator", str(link), d), 2)

    def test_a_project_rooted_in_tmp_is_not_one_big_carve_out(self):
        """Scratch means outside the REPO. The one-sided prefix check
        exempted every core file of any tree living under /tmp -- a CI
        checkout, or toy_project.sh pointed at /tmp -- and silently."""
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            self.assertEqual(
                self.call("generator", str(Path(d) / "Architecture.md"), d),
                2)
            self.assertEqual(
                self.call("generator", str(Path(d) / "src" / "a.py"), d), 0)


class TestHookResolvesVariables(HookCaller, unittest.TestCase):
    """The false positive that survived 8.1.11 and fired again in loop 10
    (journal/from-aibench-retro-20260819.md), plus the fail-open that a
    mid-loop patch of this same defect shipped -- pinned here because the
    postmortem asks for it to be found by a test and not by a loop."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- the denial that started it ---------------------------------

    def test_evaluator_tmp_reconstruction_through_a_variable(self):
        """2026-08-19 03:55. The Evaluator's contract REQUIRES rebuilding
        a prior state under /tmp; the scan read `$M` as a repo-relative
        file named '$m'. This denial is what pushed the control tower
        into patching the hook under a running loop."""
        self.assertEqual(
            self.bash("evaluator",
                      'M=/tmp/eval-check; mkdir -p "$M"; cp -r src "$M/"'),
            self.ALLOW)

    def test_unresolvable_expansion_fails_open_as_documented(self):
        """`$(...)` is not something a pattern matcher can follow. The
        module docstring says expansion is out of scope and therefore
        fails OPEN -- the code used to fail CLOSED on it."""
        self.assertEqual(self.bash("evaluator",
                                   "D=$(mktemp -d); echo x > $D/f"),
                         self.ALLOW)

    # ---- the real denials the fix must not lose ---------------------

    def test_a_resolved_core_file_is_still_denied(self):
        for role in ("generator", "evaluator"):
            self.assertEqual(
                self.bash(role, "M=Architecture.md; echo x > $M"),
                self.DENY, role)

    def test_a_resolved_boundary_breach_is_still_denied(self):
        self.assertEqual(
            self.bash("generator", "M=src/other.py; echo x > $M",
                      boundary="src/mine.py"),
            self.LOGGED)
        self.assertEqual(
            self.bash("generator", "M=src/mine.py; echo x > $M",
                      boundary="src/mine.py"),
            self.ALLOW)

    def test_goal_json_through_a_variable_is_denied(self):
        """Belt and braces: the resolution decides it, and the loose
        co-occurrence net would have caught the name anyway."""
        for role in ("planner", "generator", "evaluator", "monitor"):
            self.assertEqual(self.bash(role, "M=goal.json; echo x > $M"),
                             self.DENY, role)

    # ---- the fail-open the mid-loop patch shipped -------------------

    def test_a_later_reassignment_cannot_re_decide_an_earlier_write(self):
        """THE regression case. The 2026-08-19 patch collected
        assignments with finditer, last-write-wins, so this command --
        which writes Architecture.md at runtime -- was ALLOWED because
        the hook saw the trailing `/tmp/ok`. Resolution is per segment,
        against what precedes it."""
        self.assertEqual(
            self.bash("evaluator",
                      "M=Architecture.md; echo x > $M; M=/tmp/ok"),
            self.DENY)

    def test_reverse_order_is_decided_the_same_way(self):
        """Its mirror: the write really does land in /tmp, and a
        reassignment after it does not make it a core-file write."""
        self.assertEqual(
            self.bash("evaluator",
                      "M=/tmp/ok; echo x > $M; M=Architecture.md"),
            self.ALLOW)

    def test_resolution_is_incremental_not_global(self):
        """Unit-level statement of the same rule, so a rewrite that keeps
        the end-to-end cases green by accident still fails."""
        self.assertEqual(
            hook.bash_write_targets(
                "M=Architecture.md; echo x > $M; M=/tmp/ok"),
            ["Architecture.md"])
        self.assertEqual(
            hook.bash_write_targets("M=/tmp/a; cp x $M; M=/tmp/b; cp y $M"),
            ["/tmp/a", "/tmp/b"])


class TestHookHeredocBodyIsDataOnEveryScan(HookCaller, unittest.TestCase):
    """2026-08-19 03:02: the Planner writing the file it OWNS with
    `cat > Plan.md <<'PLANEOF'` was denied "Git write commands are
    driver-only" -- prose in the plan body put `git` and a subcommand
    word on one line. v8.1.11 truncated heredocs inside
    bash_write_targets() only, so the git net and the loose net still
    read the body as shell."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    PLAN = ("cat > Plan.md <<'PLANEOF'\n"
            "# Plan\n"
            "Check the clone with git status and confirm it is clean.\n"
            "Criteria are read from goal.json by the driver; tee the run\n"
            "to logs/latest.log.\n"
            "PLANEOF")

    def test_planner_writes_its_own_file_through_a_heredoc(self):
        self.assertEqual(self.bash("planner", self.PLAN), self.ALLOW)

    def test_the_body_cannot_manufacture_a_goal_file_denial(self):
        """The loose net reads `goal.json` and `tee` in the body. Denying
        prose is the false positive; a real write is decided by target."""
        self.assertEqual(
            self.bash("planner", self.PLAN.replace("Plan.md", "Triage.md")),
            self.ALLOW)

    def test_a_real_git_write_before_the_heredoc_is_still_denied(self):
        self.assertEqual(
            self.bash("planner", "git add -A && " + self.PLAN), self.DENY)

    def test_a_real_target_before_the_heredoc_is_still_denied(self):
        self.assertEqual(
            self.bash("generator",
                      "echo x > Architecture.md; " + self.PLAN),
            self.DENY)

    def test_the_evaluator_still_cannot_write_a_plan(self):
        """The heredoc body is data; the redirect in front of it is not."""
        self.assertEqual(self.bash("evaluator", self.PLAN), self.DENY)


class TestHookRetro20260902(HookCaller, unittest.TestCase):
    """journal/from-agentrl-retro-20260902.md problem 1 and
    journal/from-aibench-retro-20260902.md problem 2: ~110 denials
    across twelve loops, five sessions killed, one plan reshaped to
    route around the net. Two shapes behind nearly all of them -- a
    relative target under a `cd` decided against the repo root, and a
    token inside a quoted span read as a command -- plus the two listing
    forms and the escaped quote found on the way. Each false positive is
    pinned NEXT to the real denial beside it, because every one of these
    fixes narrows a net that is load-bearing."""

    def bash(self, role, cmd, boundary=""):
        return self.call(role, "Bash", {"command": cmd}, boundary)

    # ---- cd is tracked per segment, like assignments -----------------

    def test_cd_into_tmp_makes_relative_targets_scratch(self):
        for cmd in ("cd /tmp && echo x > notes.txt",
                    "cd /tmp && mkdir -p x && cp -r /repo/src x/",
                    "cd /tmp/eval && cd .. && echo hi > eval/x",
                    "M=/tmp/w; mkdir -p $M; cd $M && echo x > out.txt",
                    "(cd /tmp && tee scratch.txt < /dev/null)"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)

    def test_position_is_the_rule(self):
        """A cd AFTER the write does not rebase it -- the reverse-order
        case the v8.1.13 assignment fix mandated for its class."""
        self.assertEqual(self.bash("generator",
                                   "echo x > Plan.md; cd /tmp", "src/"),
                         self.DENY)

    def test_cd_inside_the_repo_is_still_decided(self):
        self.assertEqual(self.bash("generator",
                                   "cd src && echo x > Plan.md", "src/"),
                         self.DENY)
        self.assertEqual(self.bash("generator",
                                   "cd tests && echo x > test_a.py",
                                   "tests/"), self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "cd tests && echo x > test_a.py",
                                   "src/"), self.LOGGED)

    def test_a_cd_and_a_dotdot_resolve_to_the_real_target(self):
        """The fail-CLOSED direction of the same fix. Before 8.1.16 this
        write to a core file was ALLOWED: `../../Architecture.md` decided
        against the repo root resolved outside the repo."""
        self.assertEqual(self.bash(
            "generator", "cd src/pkg && echo x > ../../Architecture.md",
            "src/"), self.DENY)

    def test_an_unfollowable_cd_fails_open_as_documented(self):
        """Pinned as a known gap: a cd the hook cannot resolve leaves
        every later RELATIVE target undecidable, and the module docstring
        says expansion fails OPEN. An absolute target needs no cwd."""
        self.assertEqual(self.bash("generator",
                                   "cd $UNSET && echo x > Plan.md", "src/"),
                         self.ALLOW)
        self.assertEqual(self.bash("generator",
                                   "cd $UNSET && echo x > /repo/Plan.md",
                                   "src/"), self.DENY)

    # ---- loose net: quoted spans are data ----------------------------

    def test_a_grep_pattern_naming_rm_is_not_a_write(self):
        cmd = 'grep -n "rm -rf\\|shutil\\." src/x.py loop-state.json'
        self.assertEqual(self.bash("evaluator", cmd), self.ALLOW)
        self.assertEqual(self.bash("evaluator", "rm loop-state.json"),
                         self.DENY, "the real rm is still caught")
        self.assertEqual(self.bash("evaluator", 'tee "goal.json" < x'),
                         self.DENY, "a quoted TARGET is still a target")

    # ---- escaped quotes ----------------------------------------------

    def test_an_escaped_quote_does_not_end_the_span(self):
        cmd = 'python3 -c "print(f\\"{x:>5}\\")"'
        self.assertEqual(self.bash("evaluator", cmd), self.ALLOW)
        self.assertEqual(self.bash("evaluator", cmd + " > Plan.md"),
                         self.DENY, "the redirect after it is real")

    # ---- listing forms take options ----------------------------------

    def test_listing_forms_take_options(self):
        for cmd in ("git worktree list --porcelain 2>&1 | head",
                    "git stash show -p", "git stash list --oneline"):
            self.assertEqual(self.bash("evaluator", cmd), self.ALLOW, cmd)
        for cmd in ("git worktree add ../x", "git stash", "git stash pop"):
            self.assertEqual(self.bash("evaluator", cmd), self.DENY, cmd)

    # ---- one denial, one record --------------------------------------

    def test_a_multiline_command_is_one_denial_record(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "", "CLAUDE_PROJECT_DIR": d}
            cmd = "echo a\necho b\necho x > Architecture.md\necho c"
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                capture_output=True,
                input=json.dumps({"tool_name": "Bash",
                                  "tool_input": {"command": cmd}}))
            self.assertEqual(r.returncode, self.DENY)
            lines = (Path(d) / "logs" / "denials.log").read_text() \
                .splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("\\n", lines[0])


class TestTranscriptsGoToThePrimaryTree(unittest.TestCase):
    """EBFT M0-M3b, JEV 1-7, DF M0/M1a: every Tier-2 trace went with its
    worktree."""

    def test_a_worktree_session_archives_into_the_primary_journal(self):
        base = Path(tempfile.mkdtemp(prefix="cdd-tr-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        primary, wt = base / "primary", base / "wt"
        primary.mkdir()
        run = lambda c, cwd: subprocess.run(c, shell=True, cwd=cwd, text=True,
                                            capture_output=True)
        run("git init -q && git -c user.name=t -c user.email=t@t commit -q "
            "--allow-empty -m init && git worktree add -q ../wt -b loop",
            primary)
        self.assertTrue(wt.is_dir(), "worktree fixture")
        transcript = base / "s.jsonl"
        transcript.write_text('{"type":"x"}\n')
        payload = {"cwd": str(wt), "transcript_path": str(transcript),
                   "session_id": "abc"}
        r = subprocess.run([sys.executable,
                            str(HERE.parent / "hooks" / "archive_transcript.py")],
                           input=json.dumps(payload), text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0)
        got = list((primary / "journal" / "traces").glob("*-abc.jsonl"))
        self.assertEqual(len(got), 1, r.stderr)
        self.assertFalse((wt / "journal" / "traces").exists())

    def test_outside_git_it_falls_back_to_cwd(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "archive_transcript",
            HERE.parent / "hooks" / "archive_transcript.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        d = Path(tempfile.mkdtemp(prefix="cdd-nogit-")).resolve()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.assertEqual(mod.primary_tree(d), d)


class TestHookFalsePositives20261015(HookCaller, unittest.TestCase):
    """journal/retro-20261015-cross-project.md section 2A. Each case is
    the real command a deployment was denied on, beside the real denial
    the fix must not loosen."""

    def test_a1_trailing_slash_boundary_covers_the_directory_itself(self):
        # EBFT M5b: `rm -rf runs/x` against Boundary `runs/x/` -> stop.
        self.assertEqual(self.call("generator", "Bash",
                                   {"command": "rm -rf runs/x"},
                                   boundary="runs/x/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash",
                                   {"command": "rm -rf runs/xy"},
                                   boundary="runs/x/"), self.LOGGED)

    def test_a2a_merge_base_is_not_a_merge(self):
        # EBFT M3, NVFP4 L9, DF 10-10: killed the final audit each time.
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge-base HEAD origin/master"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge-tree A B"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {
            "command": "git merge feature"}), self.DENY)

    def test_a2b_git_writes_in_a_tmp_scratch_tree_are_scratch(self):
        # EBFT M5c, DF 10-10: the Evaluator's /tmp reconstruction and a
        # Planner probing a pinned revision, both denied driver-only.
        for cmd in ("cd /tmp/x && git init -q && git add . && "
                    "git commit -q -m snapshot",
                    "git -C /tmp/seta checkout abc123",
                    "D=/tmp/x; git -C $D add ."):
            self.assertEqual(self.call("evaluator", "Bash",
                                       {"command": cmd}), self.ALLOW, cmd)

    def test_a2b_push_and_unresolved_trees_stay_denied(self):
        for cmd in ("git -C /tmp/seta push",
                    "cd /tmp && git push",
                    "cd /tmp && cd - && git add .",      # cd not followed
                    'cd "/tmp/x" && git add .',          # quoted: data
                    'git -C "$D" add .',                 # unresolved $
                    "git commit -m x",
                    "git log --oneline\ngit add -A"):
            self.assertEqual(self.call("planner", "Bash",
                                       {"command": cmd}), self.DENY, cmd)

    def test_a3_shell_grouping_is_not_a_write_target(self):
        # DF 10-10 11:11: the ticket format's Run Command in a subshell.
        self.assertEqual(self.call("generator", "Bash", {
            "command": "( { python3 run.py; pytest -q; } 2>&1 | "
                       "tee logs/latest.log ) | tail -40"},
            boundary="src/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "{ echo x > src/a.py; }"}, boundary="src/"),
            self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "( pytest 2>&1 | tee Plan.md )"}, boundary="src/"),
            self.DENY)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "{ echo x > Architecture.md; }"}, boundary="src/"),
            self.DENY)

    def test_a4_a_multiline_sed_script_is_not_the_target(self):
        # JEV loop 6: GNU sed append, read as a write to `1a/`.
        cmd = "sed -i '1a\\\nimport os' src/x.py"
        self.assertEqual(self.call("generator", "Bash", {"command": cmd},
                                   boundary="src/"), self.ALLOW)
        self.assertEqual(self.call("generator", "Bash", {
            "command": "sed -i '1a\\\nimport os' Plan.md"},
            boundary="src/"), self.DENY)

    def test_a5_a_denial_names_its_net_and_keeps_the_whole_command(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "src/", "CLAUDE_PROJECT_DIR": d}
            long_cmd = "echo x > Architecture.md  # " + "y" * 400
            for cmd in (long_cmd, "git commit -m x"):
                subprocess.run([sys.executable, str(HOOK)], env=env,
                               text=True, capture_output=True,
                               input=json.dumps({"tool_name": "Bash",
                                                 "tool_input": {
                                                     "command": cmd}}))
            lines = (Path(d) / "logs" / "denials.log").read_text() \
                .splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("net=target token=architecture.md", lines[0])
            self.assertIn("net=git token=commit", lines[1])
            self.assertIn("full=-", lines[1])          # short: inline
            full = lines[0].split("full=")[1].strip()
            self.assertNotEqual(full, "-")
            self.assertEqual((Path(d) / full).read_text(),
                             "Bash: " + long_cmd)
            # the driver counts records by their leading timestamp
            self.assertTrue(all(ln[:4].isdigit() for ln in lines))


class TestHookCommentsAreData(HookCaller, unittest.TestCase):
    """8.2.1 toy run, 17:19:08: a read-only Evaluator's `cp ... /tmp/x/
    # restore clean copy` was denied as a shell write to 'copy'."""

    def test_the_live_false_positive(self):
        self.assertEqual(self.call("evaluator", "Bash", {"command":
            "cd /repo\ncp -r src tests scripts /tmp/eval_sandbox/   "
            "# restore clean copy\ncd /tmp/eval_sandbox\npython3 x.py"}),
            self.ALLOW)

    def test_a_comment_naming_git_or_rm_is_not_a_command(self):
        self.assertEqual(self.call("generator", "Bash", {"command":
            "# git commit happens in the driver\npytest -q"}), self.ALLOW)
        self.assertEqual(self.call("evaluator", "Bash", {"command":
            "ls results  # do not rm goal.json here"}), self.ALLOW)

    def test_a_quoted_hash_is_not_a_comment(self):
        # the write after the quoted '#' is still a write to a core file
        self.assertEqual(self.call("generator", "Bash", {"command":
            "echo '# heading' > Architecture.md"}), self.DENY)

    def test_a_real_write_before_the_comment_is_still_decided(self):
        self.assertEqual(self.call("generator", "Bash", {"command":
            "cp a.txt Plan.md  # harmless"}), self.DENY)
        self.assertEqual(self.call("generator", "Bash", {"command":
            'git commit -m "x"  # note'}), self.DENY)

    def test_strip_comments_unit(self):
        sys.path.insert(0, str(HOOK.parent))
        import enforce_authority as ea
        self.assertEqual(ea.strip_comments("a # b\nc"), "a \nc")
        self.assertEqual(ea.strip_comments("echo '#x' > f"), "echo '#x' > f")
        self.assertEqual(ea.strip_comments("x#y"), "x#y")


class TestHookCorpus(unittest.TestCase):
    """8.2.3: the hook's decisions as data (hook_corpus.json).

    Sixty-five probes from the 2026-10-29 audit, the twelve denials of
    the tauJudgeExp deployment in the shape its journal recorded them,
    and one case per verdict this release changed. Every earlier hook
    fix shipped a test of the command that was wrongly decided; none
    shipped a list of what must stay decided the same way.
    """

    CORPUS = json.loads((TESTS / "hook_corpus.json").read_text())

    def decide(self, case):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CDD_")}
        env["CLAUDE_PROJECT_DIR"] = self.CORPUS["project_dir"]
        if case["role"] is not None:
            env["CDD_ROLE"] = case["role"]
        if case["boundary"] is not None:
            env["CDD_BOUNDARY"] = case["boundary"]
        data = case.get("raw_stdin")
        if data is None:
            data = json.dumps({"tool_name": case["tool"],
                               "tool_input": case["input"]})
        r = subprocess.run([sys.executable, str(HOOK)], input=data,
                           capture_output=True, text=True, env=env,
                           cwd="/")
        return {0: "allow", 2: "deny"}.get(r.returncode,
                                           f"crash({r.returncode})")

    def test_every_case_is_decided_as_recorded(self):
        wrong = []
        for case in self.CORPUS["cases"]:
            got = self.decide(case)
            if got != case["expect"]:
                call = case["raw_stdin"] if "raw_stdin" in case else \
                    case["input"].get("command") or case["input"]
                wrong.append(f"{case['id']} [{case['role']}] expected "
                             f"{case['expect']}, got {got}: {call!r}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_the_corpus_is_well_formed(self):
        ids = [c["id"] for c in self.CORPUS["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        for c in self.CORPUS["cases"]:
            self.assertIn(c["expect"], ("allow", "deny"), c["id"])


class TestHookUnderOtherClis(unittest.TestCase):
    """8.3.0: the one hook, called the way Cursor and agy call it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cdd-via-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def run_hook(self, payload, role="generator", via=None, cwd=None,
                 extra_env=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_PROJECT_DIR", "CURSOR_VERSION")}
        env.update({"CDD_ROLE": role, "CDD_BOUNDARY": "src/"})
        if via != "agy":
            env["CLAUDE_PROJECT_DIR"] = str(self.root)
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, str(HOOK)] + (["--via", via] if via else []),
            env=env, text=True, capture_output=True, cwd=cwd or self.root,
            input=json.dumps(payload))

    def cursor(self, tool, **tin):
        return {"tool_name": tool, "tool_input": tin}

    def agy(self, tool, **args):
        return {"toolCall": {"name": tool, "args": args},
                "workspacePaths": [str(self.root)]}

    def test_cursor(self):
        r = self.run_hook(self.cursor("Shell", command="echo x > Plan.md",
                                      cwd=""), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Delete", file_path=str(
            self.root / "goal.json")), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Write", file_path=str(
            self.root / "src" / "a.py"), content="x"), via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))
        r = self.run_hook(self.cursor("Read", file_path="x"), via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))
        r = self.run_hook(self.cursor("RecordScreen"), via="cursor")
        self.assertEqual(r.returncode, 2)
        r = self.run_hook(self.cursor("Write", file_path="Plan.md"),
                          role="", via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))

    def test_cursor_reaching_claudes_settings_stands_aside(self):
        """Cursor runs `.claude/settings.json` hooks too, without their
        onFailure; when its own file wires the hook, that call decides."""
        call = self.cursor("Shell", command="echo x > Plan.md")
        env = {"CURSOR_VERSION": "2026.12.01"}
        self.assertEqual(self.run_hook(call, extra_env=env).returncode, 2)
        (self.root / ".cursor").mkdir()
        (self.root / ".cursor" / "hooks.json").write_text(
            json.dumps(loop.HOOK_WIRING["cursor"][1]))
        self.assertEqual(self.run_hook(call, extra_env=env).returncode, 0)

    def test_agy(self):
        def said(r):
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout).get("decision")
        self.assertEqual(said(self.run_hook(self.agy(
            "run_command", CommandLine="echo x > Architecture.md"),
            via="agy")), "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "run_command", CommandLine="git commit -m x"), via="agy")),
            "deny")
        # a relative target under its Cwd is decided there
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "run_command", CommandLine="echo x > notes.txt",
            Cwd="/tmp/cdd-x"), via="agy")))
        self.assertEqual(said(self.run_hook(self.agy(
            "write_file", Path=str(self.root / "Plan.md"), Content="x"),
            via="agy")), "deny")
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "edit_file", Path=str(self.root / "src" / "a.py"),
            Target="a", Replacement="b"), via="agy")))
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "view_file", AbsolutePath="/etc/hostname"), via="agy")))
        # the toy run on 8.3.0: hydrogen reads with `read_file`
        self.assertEqual(said(self.run_hook(self.agy(
            "read_file", path=str(self.root / "Plan.md")), via="agy")),
            "ask")
        self.assertEqual(said(self.run_hook(self.agy(
            "delete_file", path=str(self.root / "goal.json")), via="agy")),
            "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "browser_click_element"), via="agy")), "deny")
        self.assertEqual(said(self.run_hook(self.agy(
            "write_file", Content="no path"), via="agy")), "deny")
        self.assertEqual("ask", said(self.run_hook(self.agy(
            "write_file", Path=str(self.root / "Plan.md")), role="",
            via="agy")))
        log = (self.root / "logs" / "denials.log").read_text()
        self.assertIn("Architecture.md", log)

    def test_agy_runs_it_from_the_agents_directory(self):
        (self.root / ".agents").mkdir()
        payload = {"toolCall": {"name": "write_file", "args": {
            "Path": "Plan.md"}}}                     # no workspacePaths
        r = self.run_hook(payload, via="agy", cwd=self.root / ".agents")
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        self.assertTrue((self.root / "logs" / "denials.log").exists())


class TestPreviewHook(HookCaller, unittest.TestCase):
    """A11 S3, A5: the hook's preview rules."""

    def test_strategist_writes_only_its_contract(self):
        self.assertEqual(self.call("strategist", "Write",
                                   {"file_path": "/repo/Experiment.md"}),
                         self.ALLOW)
        self.assertEqual(self.call("strategist", "Write",
                                   {"file_path": "/repo/strategy.json"}),
                         self.ALLOW)
        for f in ("Plan.md", "Findings.md", "src/a.py", "Goal.md"):
            self.assertEqual(self.call("strategist", "Write",
                                       {"file_path": f"/repo/{f}"}),
                             self.DENY, f)

    def test_the_contract_and_findings_are_closed_to_other_roles(self):
        for role in ("planner", "generator", "evaluator"):
            for f in ("Experiment.md", "Findings.md", "goal-state.json"):
                self.assertEqual(self.call(role, "Write",
                                           {"file_path": f"/repo/{f}"}),
                                 self.DENY, f"{role} {f}")

    def test_s3_a_logged_write_leaves_a_record(self):
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "src/a.py", "CLAUDE_PROJECT_DIR": root}
            r = subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True,
                capture_output=True, cwd=root,
                input=json.dumps({"tool_name": "Bash", "tool_input": {
                    "command": "echo x > src/b.py"}}))
            self.assertEqual(r.returncode, 0)
            log = Path(root, "logs", "bash-writes.log").read_text()
            self.assertIn("src/b.py", log)
            self.assertFalse(Path(root, "logs", "denials.log").exists())

    def test_a11_the_monitor_role_is_gone(self):
        self.assertEqual(self.call("monitor", "Write",
                                   {"file_path": "/repo/logs/x.log"}),
                         self.DENY)


class TestPreview2Forbid(HookCaller, unittest.TestCase):
    """1a: Goal.md's forbid_read / forbid_text, as the hook enforces them."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        Path(self.root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_read": ["bench/train.py"],
            "forbid_text": ["api.openai.com"]}))

    def decide(self, tool, tin, role="generator"):
        env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": "src/",
               "CLAUDE_PROJECT_DIR": self.root}
        r = subprocess.run([sys.executable, str(HOOK)], env=env, text=True,
                           capture_output=True, cwd=self.root,
                           input=json.dumps({"tool_name": tool,
                                             "tool_input": tin}))
        return r.returncode

    def test_reading_is_denied_running_is_not(self):
        D, A = self.DENY, self.ALLOW
        for tool, tin, want in (
                ("Read", {"file_path": f"{self.root}/bench/train.py"}, D),
                ("Grep", {"pattern": "loss", "path": "bench"}, D),
                ("Glob", {"pattern": "bench/*.py"}, A),
                ("Bash", {"command": "cat bench/*.py"}, D),
                ("Bash", {"command": "grep -rn loss bench/"}, D),
                ("Bash", {"command": "git show HEAD:bench/train.py"}, D),
                ("Bash", {"command": "python3 bench/train.py --config c"}, A),
                ("Bash", {"command": 'grep -n "bench/train.py" README.md'}, A),
                ("Bash", {"command": "cat bench/report.py"}, A),
                ("Bash", {"command": "curl https://api.openai.com/v1"}, D),
                ("Grep", {"pattern": "loss"}, D),             # whole tree
                ("Bash", {"command": "grep -rn loss ."}, D),
                ("Grep", {"pattern": "loss", "path": "src"}, A),
                ("Bash", {"command": "git diff --stat HEAD -- bench"}, A),
                ("Bash", {"command": "git log --format=%h -- bench"}, A),
                ("Bash", {"command": "git log -p -- bench"}, D),
                ("Bash", {"command": "git diff HEAD -- bench"}, D),
                ("Grep", {"pattern": "", "glob": "**/Goal.md"}, A),
                ("Grep", {"pattern": "x", "glob": "*.md", "path": "bench"}, A),
                ("Grep", {"pattern": "x", "glob": "**/*.py"}, D),
                ("Grep", {"pattern": "x", "glob": "*.{py,md}"}, D),
                ("Grep", {"pattern": "", "glob": "**/{Goal.md,Concept.md}"}, A),
                ("Grep", {"pattern": "x", "glob": "bench/{train,eval}.py"}, D),
                ("Grep", {"pattern": "x", "glob": "*.{md"}, D),
                ("Grep", {"pattern": "x", "target_directory": "src"}, A),
                ("Grep", {"pattern": "x", "where": self.root + "/src/a.py"}, A),
                ("Grep", {"pattern": "x", "where": self.root + "/bench"}, D),
                ("Grep", {"pattern": "x", "glob": "*.py", "path": "bench"}, D),
                ("Read", {"file_path": "journal/traces/s.jsonl"}, D),
                ("Read", {"file_path": "bench/train.py/x"}, D),
                ("Grep", {"pattern": "x", "path": self.root}, D),
                ("Grep", {"pattern": "x", "path": self.root + "/"}, D),
                ("Bash", {"command": "grep -r lr journal/traces"}, D)):
            self.assertEqual(self.decide(tool, tin), want, f"{tool} {tin}")

    def test_a_search_reads_only_what_is_under_it_and_its_glob_matches(self):
        """The preview.3 panel toy: a Cursor Grep of `.claude` filtered to
        *.md/*.py was denied for a forbidden .sh under it; one of
        `.claude/hooks` for `*.py` was denied for bench/train.py."""
        Path(self.root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_read": ["bench/train.py",
                                         ".claude/driver/t.sh"]}))
        traces = Path(self.root, "journal", "traces")
        traces.mkdir(parents=True)
        (traces / "s.jsonl").write_text("{}")
        D, A, r = self.DENY, self.ALLOW, self.root
        for tin, want in (
                ({"pattern": "x", "file_path": f"{r}/.claude",
                  "glob": "**/*.{md,py}"}, A),
                ({"pattern": "x", "file_path": f"{r}/.claude/hooks",
                  "glob": "*.py"}, A),
                ({"pattern": "x", "file_path": f"{r}/.claude",
                  "glob": "*.sh"}, D),
                ({"pattern": "x", "file_path": f"{r}/.claude"}, D),
                ({"pattern": "x", "glob": "**/*.jsonl"}, D),   # the traces
                ({"pattern": "x", "glob": "**/Goal.md"}, A),
                ({"pattern": "x", "path": "journal", "glob": "*.md"}, A)):
            self.assertEqual(self.decide("Grep", tin), want, str(tin))

    def test_the_full_record_keeps_a_long_denied_command_whole(self):
        """preview.4 live: the denied part of a 2 KB audit command was
        past the 600-character cut, in the full record too."""
        cmd = "echo " + "x" * 2000 + "; cat bench/train.py # THE-END"
        self.assertEqual(self.decide("Bash", {"command": cmd}), self.DENY)
        full = list(Path(self.root, "logs", "denials").glob("*.txt"))
        self.assertTrue(full)
        self.assertIn("THE-END", full[0].read_text())

    def test_it_binds_every_role(self):
        for role in ("strategist", "planner", "evaluator"):
            self.assertEqual(self.decide("Bash", {"command": "head "
                                                  "bench/train.py"}, role),
                             self.DENY, role)


class TestPreview2ForbidWrite(HookCaller, unittest.TestCase):

    def test_a_listed_path_is_denied_not_logged(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        Path(root, "Goal.md").write_text(md_contract("Goal", {
            "goal": "g", "forbid_write": ["bench/train.py", "configs/*"]}))

        def decide(tool, tin):
            env = {**os.environ, "CDD_ROLE": "generator",
                   "CDD_BOUNDARY": "configs/,src/",
                   "CLAUDE_PROJECT_DIR": root}
            return subprocess.run(
                [sys.executable, str(HOOK)], env=env, text=True, cwd=root,
                capture_output=True, input=json.dumps(
                    {"tool_name": tool, "tool_input": tin})).returncode
        self.assertEqual(decide("Bash", {"command": "echo x >> bench/train.py"}),
                         self.DENY)                  # was only logged (S3)
        self.assertEqual(decide("Write", {"file_path":
                                          f"{root}/configs/base.json"}),
                         self.DENY)                  # inside the Boundary
        self.assertEqual(decide("Write", {"file_path": f"{root}/src/a.py"}),
                         self.ALLOW)

