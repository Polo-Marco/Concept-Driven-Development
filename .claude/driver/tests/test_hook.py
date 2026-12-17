"""The PreToolUse hook: who may write what, by any tool.

Verdicts live in hook_corpus.json (TestHookCorpus); the classes here
hold what a verdict alone cannot: the parser's units, the records a
denial leaves, real files (symlinks, Goal.md), and other CLIs."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from harness import HERE, HOOK, TESTS, hook, hook_verdict, loop, md_contract


class TestHookCorpus(unittest.TestCase):
    """Every case in hook_corpus.json is decided as recorded."""

    CORPUS = json.loads((TESTS / "hook_corpus.json").read_text())

    def test_every_case_is_decided_as_recorded(self):
        wrong = []
        for case in self.CORPUS["cases"]:
            got = hook_verdict(case["role"], case.get("tool"),
                               case.get("input"), case["boundary"],
                               self.CORPUS["project_dir"],
                               case.get("raw_stdin"))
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
            self.assertIn(c["expect"], ("allow", "deny", "logged"), c["id"])

    def test_the_process_decides_as_the_function_does(self):
        """hook_verdict() runs the hook in-process; a CLI runs a
        process. One case per (verdict, raw stdin or not) through the
        real executable."""
        picked = {}
        for c in self.CORPUS["cases"]:
            key = (c["expect"], "raw_stdin" in c)
            picked.setdefault(key, c)
        self.assertEqual({k[0] for k in picked},
                         {"allow", "deny", "logged"})
        for c in picked.values():
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("CDD_")}
            env["CLAUDE_PROJECT_DIR"] = self.CORPUS["project_dir"]
            if c["role"] is not None:
                env["CDD_ROLE"] = c["role"]
            if c["boundary"] is not None:
                env["CDD_BOUNDARY"] = c["boundary"]
            data = c.get("raw_stdin") or json.dumps(
                {"tool_name": c["tool"], "tool_input": c["input"]})
            r = subprocess.run([sys.executable, str(HOOK)], input=data,
                               env=env, text=True, capture_output=True,
                               cwd="/")
            got = {2: "deny"}.get(r.returncode) or (
                "logged" if "CDD authority: LOGGED" in r.stderr
                else "allow" if r.returncode == 0 else r.returncode)
            self.assertEqual(got, c["expect"], c["id"])


class TestBashWriteTargets(unittest.TestCase):
    """bash_write_targets() and strip_comments(): what the shell scan
    reads as a write target, below the verdicts."""

    def test_targets(self):
        for cmd, want in (
                ("def f(x: str) -> int:", []),          # an annotation
                ("    def run_tests(self) -> dict:", []),
                ("python3 -c 'lambda a -> b'", []),
                ("echo x > Plan.md", ["Plan.md"]),
                ("cat a >> b.txt", ["b.txt"]),
                ("pytest -q 2> err.txt", ["err.txt"]),
                ("pytest 2>&1 | tee logs/run.log", ["logs/run.log"]),
                ("if s['reward'] >= 1:", []),           # a comparison
                ("python3 - <<'PY'\nopen('Architecture.md').read()\n"
                 "x = 1 > 0\nPY", []),                   # heredoc body
                # assignments resolve in order, not globally
                ("M=Architecture.md; echo x > $M; M=/tmp/ok",
                 ["Architecture.md"]),
                ("M=/tmp/a; cp x $M; M=/tmp/b; cp y $M",
                 ["/tmp/a", "/tmp/b"])):
            self.assertEqual(hook.bash_write_targets(cmd), want, cmd)
        self.assertNotIn("/dev/null",
                         hook.bash_write_targets("rm -f x > /dev/null"))

    def test_strip_comments(self):
        self.assertEqual(hook.strip_comments("a # b\nc"), "a \nc")
        self.assertEqual(hook.strip_comments("echo '#x' > f"),
                         "echo '#x' > f")
        self.assertEqual(hook.strip_comments("x#y"), "x#y")


class TestBoundaryParsing(unittest.TestCase):
    """CDD_BOUNDARY as the Planner writes it (backticked, quoted,
    padded) parses to paths, and still constrains."""

    def parse(self, value: str) -> list:
        prev = os.environ.get("CDD_BOUNDARY", "")
        os.environ["CDD_BOUNDARY"] = value
        self.addCleanup(os.environ.__setitem__, "CDD_BOUNDARY", prev)
        return hook.boundary_env()

    def test_markup_parses_to_bare_paths(self):
        for value, want in (
                ("`src/wordfreq/counter.py`, `tests/test_cli.py`",
                 ["src/wordfreq/counter.py", "tests/test_cli.py"]),
                ("\"src/a.py\", 'tests/b.py'", ["src/a.py", "tests/b.py"]),
                ("  ` src/a.py ` ,\n`tests/`  ", ["src/a.py", "tests/"]),
                ("src/a.py, tests/", ["src/a.py", "tests/"])):
            self.assertEqual(self.parse(value), want, value)

    def test_a_backticked_boundary_admits_its_own_files(self):
        b = self.parse("`src/wordfreq/counter.py`, `tests/test_cli.py`")
        for f in ("src/wordfreq/counter.py", "tests/test_cli.py"):
            self.assertIsNone(hook.check_write("generator", f, b), f)

    def test_tolerance_is_not_a_pass_all(self):
        b = self.parse("`src/wordfreq/counter.py`")
        self.assertIsNotNone(
            hook.check_write("generator", "src/other/thing.py", b))
        self.assertIsNotNone(hook.check_write("generator", "src", b))

    def test_core_files_stay_denied_inside_a_wide_boundary(self):
        b = self.parse("`src/`, `Architecture.md`")
        self.assertIsNotNone(
            hook.check_write("generator", "architecture.md", b))
        self.assertIsNone(hook.check_write("generator", "src/a.py", b))


class TestDenialRecords(unittest.TestCase):
    """What a denial or a logged write leaves in logs/ for the driver."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=os.path.expanduser("~"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def bash(self, cmd, boundary="src/"):
        return hook_verdict("generator", "Bash", {"command": cmd},
                            boundary, self.root)

    def denials(self):
        return Path(self.root, "logs", "denials.log").read_text() \
            .splitlines()

    def test_one_line_per_denial_naming_its_net(self):
        long_cmd = "echo x > Architecture.md  # " + "y" * 400
        self.assertEqual(self.bash(long_cmd), "deny")
        self.assertEqual(self.bash("git commit -m x"), "deny")
        self.assertEqual(self.bash("echo a\necho b\necho x > README.md"),
                         "deny")
        lines = self.denials()
        self.assertEqual(len(lines), 3)        # a multiline call: one line
        self.assertTrue(all(ln[:4].isdigit() for ln in lines))
        self.assertIn("generator", lines[0])
        self.assertIn("net=target token=architecture.md", lines[0])
        self.assertIn("net=git token=commit", lines[1])
        self.assertIn("full=-", lines[1])          # short: inline
        self.assertIn("\\n", lines[2])
        full = lines[0].split("full=")[1].strip()
        self.assertEqual(Path(self.root, full).read_text(),
                         "Bash: " + long_cmd)

    def test_a_logged_write_is_recorded_not_denied(self):
        self.assertEqual(self.bash("echo x > src/b.py", "src/a.py"),
                         "logged")
        log = Path(self.root, "logs", "bash-writes.log").read_text()
        self.assertIn("src/b.py", log)
        self.assertFalse(Path(self.root, "logs", "denials.log").exists())


class TestHookScratchCarveOut(unittest.TestCase):
    """/tmp is scratch for every role, decided on the RESOLVED path and
    only outside the repo."""

    def write(self, path, root, role="generator"):
        return hook_verdict(role, "Write", {"file_path": path,
                                            "content": "x"}, "src/", root)

    def test_tmp_scratch_allowed_for_every_role(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            for role in ("evaluator", "generator", "planner"):
                self.assertEqual(
                    self.write("/tmp/evaluator_recheck.py", d, role),
                    "allow", role)

    def test_symlink_out_of_tmp_is_decided_on_the_target(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
            (Path(d) / "Architecture.md").write_text("# arch\n")
            link = Path(tempfile.mkdtemp()) / "sneaky"
            link.symlink_to(Path(d) / "Architecture.md")
            self.addCleanup(shutil.rmtree, link.parent, ignore_errors=True)
            self.assertEqual(self.write(str(link), d), "deny")

    def test_a_project_rooted_in_tmp_is_not_one_big_carve_out(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            self.assertEqual(self.write(f"{d}/Architecture.md", d), "deny")
            self.assertEqual(self.write(f"{d}/src/a.py", d), "allow")


class TestForbid(unittest.TestCase):
    """Goal.md's forbid_read, forbid_text and forbid_write."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.put("bench/train.py")      # a directory read needs it there
        self.goal(forbid_read=["bench/train.py"],
                  forbid_text=["api.openai.com"])

    def put(self, rel, text="x", root=None):
        p = Path(root or self.root, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def worktree(self):
        """(primary, linked worktree): the data is only in the primary."""
        wt = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wt, ignore_errors=True)
        Path(wt, ".git").write_text(
            f"gitdir: {self.root}/.git/worktrees/wt\n")
        self.put("data/private/a.pdf")
        for r in (self.root, wt):
            self.put("src/a.py", root=r)
        Path(self.root, "Goal.md").unlink()
        return self.root, wt

    def lists(self, root, **forbid):
        self.put(".claude/cdd.json", json.dumps(forbid), root)

    def goal(self, **forbid):
        Path(self.root, "Goal.md").write_text(
            md_contract("Goal", {"goal": "g", **forbid}))

    def decide(self, tool, tin, role="generator", boundary="src/"):
        return hook_verdict(role, tool, tin, boundary, self.root)

    def test_reading_is_denied_running_is_not(self):
        D, A, r = "deny", "allow", self.root
        for tool, tin, want in (
                ("Read", {"file_path": f"{r}/bench/train.py"}, D),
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
                ("Grep", {"pattern": "x", "where": r + "/src/a.py"}, A),
                ("Grep", {"pattern": "x", "where": r + "/bench"}, D),
                ("Grep", {"pattern": "x", "glob": "*.py", "path": "bench"}, D),
                ("Read", {"file_path": "journal/traces/s.jsonl"}, D),
                ("Read", {"file_path": "bench/train.py/x"}, D),
                ("Grep", {"pattern": "x", "path": r}, D),
                ("Grep", {"pattern": "x", "path": r + "/"}, D),
                ("Bash", {"command": "grep -r lr journal/traces"}, D)):
            self.assertEqual(self.decide(tool, tin), want, f"{tool} {tin}")

    def test_a_search_reads_only_what_is_under_it_and_its_glob_matches(self):
        self.goal(forbid_read=["bench/train.py", ".claude/driver/t.sh"])
        self.put(".claude/driver/t.sh")
        traces = Path(self.root, "journal", "traces")
        traces.mkdir(parents=True)
        (traces / "s.jsonl").write_text("{}")
        D, A, r = "deny", "allow", self.root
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

    def test_git_reads_what_it_does_not_exclude(self):
        self.goal(forbid_read=["bench/train.py", "data"])
        D, A = "deny", "allow"
        for cmd, want in (
                ("git diff A..B -- . ':!bench/train.py' ':!data'", A),
                ("git diff A..B -- . ':(exclude)bench' ':^data/'", A),
                (f"git diff A..B -- . ':!{self.root}/bench/train.py' :!data",
                 A),
                ("git diff A..B -- . ':!bench/train.py'", D),   # data is in .
                ("git diff A..B -- bench ':!bench/eval.py'", D),
                ("git show :bench/train.py", D),                # the index
                ("git diff A -- bench/train.py | wc -c", D),
                ("git diff --quiet A -- bench/train.py", A),
                ("cat ':!bench/train.py'", A)):
            self.assertEqual(self.decide("Bash", {"command": cmd}), want, cmd)
        why = Path(self.root, "logs", "denials.log").read_text()
        self.assertIn("--quiet", why)                   # the way out

    def test_a_copy_or_archive_reads_what_it_holds(self):
        """A1 (preview.7 toy goal review): a directory copy or archive
        read the forbidden file while the hook allowed it."""
        copy = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, copy, ignore_errors=True)
        Path(copy, "bench").mkdir()
        Path(copy, "bench", "train.py").write_text("x")
        D, A, r = "deny", "allow", self.root
        for cmd, want in (
                ("tar cf - bench | tar xOf -", D),
                ("tar czf /tmp/b.tgz bench", D),
                ("tar xOf /tmp/b.tgz bench/train.py", D),
                ("zip -r /tmp/b.zip bench", D),
                ("unzip -p /tmp/b.zip bench/train.py", D),
                ("git archive HEAD bench", D),
                ("git archive HEAD", D),
                ("rsync -a bench/ /tmp/bb/", D),
                ("cp -r bench /tmp/bb", D),
                ("cp -r * /tmp/x", D),
                ("tar cf - . | tar xOf -", D),
                ("find bench -name '*.py' -exec cat {} +", D),
                ("find . -name '*.py' -exec cat {} +", D),
                (f"cat {copy}/bench/train.py", D),     # the copy is guarded
                ("cp -a . /tmp/whole", A),               # an audit's copy
                (f"cp -r {r} /tmp/whole", A),
                ("rsync -a ./ /tmp/w/", A),
                ("tar czf /tmp/all.tgz .", A),
                ("tar --exclude=bench/train.py -czf - . | wc -c", A),
                ("rsync -a --exclude bench bench /tmp/q", A),
                ("zip -r /tmp/b.zip bench -x bench/train.py", A),
                ("git archive HEAD -o /tmp/h.tar", A),
                ("git archive HEAD bench ':!bench/train.py'", A),
                ("find . -name '*.md' -exec cat {} +", A),
                ("find bench -name '*.py'", A),
                ("tar xzf /tmp/all.tgz -C /tmp/u", A),
                ("cp -r src /tmp/s", A),
                (f"ls {copy}", A)):
            self.assertEqual(self.decide("Bash", {"command": cmd}, "evaluator"),
                             want, cmd)
        for tool, tin, want in (
                ("Read", {"file_path": f"{copy}/bench/train.py"}, D),
                ("Grep", {"pattern": "x", "path": copy}, D),
                ("Grep", {"pattern": "x", "path": copy, "glob": "*.md"}, A)):
            self.assertEqual(self.decide(tool, tin, "evaluator"), want, tin)

    def test_packing_is_held_however_its_options_are_written(self):
        """preview.16: `tar cf` was held and `tar -cf` was not, nor
        `cp -rf`, `rsync -x`, `7z l`: one list of value options stood for
        every tool. Found by trying goal 7's 660 forbidden strings on the
        rule that was to replace them."""
        self.goal(forbid_read=["data/private", "data/p.tar", "*_owner*"])
        self.put("data/private/a.txt")
        self.put("data/p.tar")
        self.put("data/pub/b.txt")
        P, X, r = "data/private", "/tmp/x.tar", self.root
        held = [f"tar {o} {P}" for o in (
                    f"cf {X}", f"-cf {X}", f"-czf {X}", f"-c -f {X}",
                    f"-cf{X}", f"--create --file={X}", f"-c --file {X}",
                    f"-rf {X}", f"--append --file={X}", f"-cf {X} src")]
        held += [f"tar {o}" for o in (
                    f"-cf {X} -C data private", f"-cf {X} -C {P} .",
                    f"-C{P} -cf {X} .", f"-cC {P} -f {X} .",
                    f"--create --directory={P} --file={X} .",
                    f"-cf {X} data", f"-Af {X} data/p.tar",
                    "-xf data/p.tar", "-f data/p.tar -x", "-tvf data/p.tar",
                    "--list --file=data/p.tar", "--get --file data/p.tar")]
        held += [f"cp {o} {P} /tmp/y" for o in (
                    "-r", "-rf", "-r -f", "-r -x", "-r -i", "--recursive")]
        held += [f"cp {o} {P}" for o in (
                    "-rt /tmp/y", "-r -t /tmp/y",
                    "-r --target-directory=/tmp/y",
                    "--target-directory /tmp/y -r")]
        held += [f"cp {o} {P}/a.txt" for o in (
                    "-t /tmp/y", "-ft /tmp/y", "--target-directory=/tmp/y")]
        held += [f"rsync {o} {P} /tmp/y" for o in (
                    "-a", "-t", "-x", "-a -C", "-a -X", "-a -i", "-a -e ssh")]
        held += [f"rsync {P}/", f"zip -r - {P}", "7z l data/p.tar",
                 "7z x data/p.tar -o/tmp/y", f"7z a /tmp/x.7z {P}",
                 f"git add -f {P}/a.txt", f"git add src {P}"]
        free = [f"tar -cf {X} src", f"tar -cf {X} .", f"tar -cf {X} -C {r} .",
                f"tar -cf {X} -C data pub", f"tar -C data -cf {X} pub",
                f"tar -cC data -f {X} pub", f"tar -rf {X} .",
                f"tar --create --file={X} .", f"tar --append --file={X} .",
                "tar -xf /tmp/z.tar -C data", "tar -xC data -f /tmp/z.tar",
                "tar -xf /tmp/z.tar --directory=data", "tar -tf /tmp/z.tar",
                f"tar -czf {X} --exclude {P} --exclude=data/p.tar data",
                "cp -rf src /tmp/y", "cp -rt /tmp/y src", "cp -rt /tmp/y .",
                "cp -r --target-directory=/tmp/y .",
                "cp -r -f . /tmp/y", "cp -f src/a.py data/pub/",
                "rsync -t src/ /tmp/y", "rsync -x . /tmp/y", "zip -r - src",
                "7z l /tmp/z.7z", "7z a /tmp/x.7z src", "git add -A",
                "git add src", f"git add . ':!{P}'",
                "git add . ':!notes_owner'"]
        for cmds, want in ((held, "deny"), (free, "allow")):
            for cmd in cmds:
                # as the user's own session: no role's git rule in the way
                self.assertEqual(self.decide("Bash", {"command": cmd}, ""),
                                 want, cmd)

    def test_the_audit_record_may_quote_a_forbidden_text(self):
        self.goal(forbid_text=["git clone"], forbid_write=["verdict.json"])
        r, quote = self.root, {"content": "denied: `git clone . /tmp/x`"}
        for path, role, want in (
                ("Evaluation.md", "evaluator", "allow"),
                ("/tmp/p/tree/Evaluation.md", "evaluator", "allow"),
                ("verdict.json", "evaluator", "deny"),      # forbid_write
                ("notes.md", "evaluator", "deny"),
                ("src/run.sh", "generator", "deny"),
                ("Evaluation.md", "generator", "deny")):    # the matrix
            tin = {"file_path": path if path.startswith("/")
                   else f"{r}/{path}", **quote}
            self.assertEqual(self.decide("Write", tin, role), want, path)
        self.assertEqual(self.decide("Bash", {"command": "git clone . /tmp/x"},
                                     "evaluator"), "deny")

    def test_the_loops_own_papers_may_name_a_forbidden_text(self):
        """preview.16: a contract, a plan and four audits were refused
        for saying which path they had left alone. A body that runs is
        not a paper."""
        self.goal(forbid_text=["git clone"])
        say = "keep off `git clone`\nEOF"
        for path, role in (("Experiment.md", "strategist"),
                           ("strategy.json", "strategist"),
                           ("Plan.md", "planner")):
            self.assertEqual(self.decide("Write", {
                "file_path": f"{self.root}/{path}", "content": say}, role),
                "allow", path)
        for cmd, want in (
                (f"cat > Evaluation.md <<'EOF'\n{say}", "allow"),
                (f"cd {self.root}; cat >> ./Evaluation.md <<EOF\n{say}; ls",
                 "deny"),                   # its backticks run
                (f"cat <<\"EOF\" > verdict.json && ls\n{say}", "allow"),
                ("cat > Evaluation.md <<EOF\nkeep off git clone\nEOF\nls",
                 "allow"),
                (f"cat > Evaluation.md <<'EOF'\n{say}\ngit clone . /tmp/x",
                 "deny"),
                (f"bash > Evaluation.md <<'EOF'\n{say}", "deny"),
                (f"cat > Evaluation.md <<'EOF' | bash\n{say}", "deny"),
                (f"cat > Evaluation.md <<'A'; bash <<'EOF'\nx\nA\n{say}",
                 "deny"),
                (f"cat > /tmp/run.sh <<'EOF'\n{say}", "deny"),
                ("git clone . x > Evaluation.md <<'EOF'\nx\nEOF", "deny")):
            self.assertEqual(self.decide("Bash", {"command": cmd},
                                         "evaluator"), want, cmd)

    def test_the_full_record_keeps_a_long_denied_command_whole(self):
        cmd = "echo " + "x" * 2000 + "; cat bench/train.py # THE-END"
        self.assertEqual(self.decide("Bash", {"command": cmd}), "deny")
        full = list(Path(self.root, "logs", "denials").glob("*.txt"))
        self.assertTrue(full)
        self.assertIn("THE-END", full[0].read_text())

    def test_an_entry_holds_however_it_is_spelled(self):
        """preview.15 (journal/retro-20261217-twaiocrv2.md, problem 7.3):
        an absolute entry inside the project held nothing, while `init`
        printed that the hook held it. The data of a project whose loop
        runs in a worktree is in the primary tree."""
        primary, wt = self.worktree()
        out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        for e in ("data/private", "./data/private/", "data/private/*",
                  "data/private/**", f"{primary}/data/private",
                  f"{primary}/data/private/*", "*private/*", "**/private"):
            for root in (primary, wt):
                self.lists(root, forbid_read=[e])
                for role, tool, tin, want in (
                        ("evaluator", "Bash",
                         {"command": "cat data/private/a.pdf"}, "deny"),
                        ("evaluator", "Bash", {"command": f"cat {primary}"
                                               "/data/private/a.pdf"}, "deny"),
                        (None, "Read", {"file_path": f"{primary}/data/private"
                                        "/a.pdf"}, "deny"),
                        ("generator", "Grep", {"pattern": "x", "path":
                                               f"{primary}/data"}, "deny"),
                        ("evaluator", "Read",
                         {"file_path": f"{root}/src/a.py"}, "allow"),
                        ("evaluator", "Bash", {"command": f"cp -r {out} "
                                               "/tmp/y"}, "allow")):
                    self.assertEqual(hook_verdict(role, tool, tin, "", root),
                                     want, (e, root == wt, tin))
        self.lists(primary, forbid_read=[f"{out}/owner"])      # outside it
        for cmd, want in ((f"cat {out}/owner/a", "deny"),
                          (f"cat {out}/other/a", "allow")):
            self.assertEqual(hook_verdict("evaluator", "Bash",
                                          {"command": cmd}, "", primary),
                             want, cmd)

    def test_a_command_that_names_it_is_denied_unless_it_runs_a_program(self):
        """Problem 7.2: a list of readers is never complete -- `pdfinfo`,
        `jq`, `ls`, `find` and `chmod` passed, and `cat` behind a
        wrapper, a shell or a `cd`."""
        primary, wt = self.worktree()
        for root in (primary, wt):
            self.lists(root, forbid_read=["data/private"])
        P, f = "data/private", "data/private/a.pdf"
        deny = [
            f"pdfinfo {f}", f"jq . {P}/x.json", f"mutool show {f}",
            f"chmod u+rx {P}", "chmod -R u+rx data", f"ls {P}",
            f"find {P} -name '*.pdf'", f"find -L {P}", f"mv {f} /tmp/a",
            f"ln -s {P} x", f"cp {f} /tmp/", f"scp {f} host:", f"cat {P}/*",
            f"curl -F file=@{f} http://localhost/up", f"timeout 60 cat {f}",
            f"sudo -u me cat {f}", f"cd {P} && cat a.pdf",
            "cd data && cat private/a.pdf", f"bash -c 'cat {f}'",
            f"sh -lc \"pdfinfo {f}\"", f"D={P}; head -3 $D/a.pdf",
            f"for x in {P}/*; do pdfinfo \"$x\"; done",
            f"ls data | xargs -I{{}} cat {P}/{{}}", f"cat < {f}",
            f"while read l; do echo $l; done < {f}", f"echo \"$(cat {f})\"",
            f"x=`head -1 {f}`", f"cat \\\n  {f}", "cat data/{public,private}/a",
            f"cat $SOMEWHERE/{f}", f"git -C . show HEAD:{f}",
            f"cd src && git show HEAD:{f}", f"python3 -m json.tool {f}",
            f"python3 -c \"print(open('{f}').read())\"",
            f"python3 - {f} <<'E'\nimport sys\nE",
            f"python3 - <<'E'\nimport json\njson.load(open('{f}'))\nE",
            f"bash <<'E'\ncat {f}\nE", f"perl -ne print {f}",
            f"python3 .claude/driver/loop.py pair run -- cat {f}",
            f"python3 .claude/driver/loop.py pair run -- 'ls src; cat {f}'"]
        allow = [
            f"python3 src/a.py --in {P}", f"python3 -u src/a.py {f} | tail",
            f"uv run --frozen python src/a.py {P}", f"./src/run.sh {f}",
            f".venv/bin/python src/a.py {P}", f"bash src/run.sh {P}",
            f"PYTHONPATH=src python3 -m a {f}", f"uv run src/a.py {f}",
            f"nohup python3 src/a.py {P} > logs/x 2>&1 &",
            f"python3 src/a.py \\\n  --in {P}",
            f"for x in {P}/*; do python3 src/a.py \"$x\"; done",
            f"python3 .claude/driver/loop.py pair run -- python3 src/a.py {P}",
            f"python3 .claude/driver/loop.py note 'never read {P}'",
            f"echo {P}", f"test -d {P} && echo there", f"ls -ld {P}",
            f"sha256sum {f}", f"wc -c < {f}", f"du -sh {P}", "ls data",
            f"git commit -m 'never read {P}'", "cat data/private.md",
            f"cat > notes.md <<'E'\ncat {f}\n{P} is the owner's\nE",
            f"cat notes.md  # not {f}", f"grep -rn '{P}' src",
            f"grep -rne {P} src", f"find . -path ./{P} -prune -o -print",
            f"find data \\( -path {P} -prune \\) -o -print",
            f"rsync -a --exclude {P} . /tmp/x", "curl https://x.y/data/private",
            f"awk '/private/ {{print}}' notes.md",
            "mkdir -p /tmp/w && git archive HEAD src | tar -x -C /tmp/w"]
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": primary}):
            for cmds, want in ((deny, True), (allow, False)):
                for cmd in cmds:
                    why = hook.forbid_problem("Bash", {"command": cmd},
                                              primary)
                    self.assertEqual(bool(why), want, (cmd, why))
        for tin, want in (({"pattern": "*", "path": P}, "deny"),
                          ({"pattern": f"{P}/**/*.pdf"}, "deny"),
                          ({"pattern": "**/*.py"}, "allow")):
            self.assertEqual(hook_verdict("evaluator", "Glob", tin, "",
                                          primary), want, tin)

    def test_a_directory_is_read_only_where_the_entry_is(self):
        """Ten audits were denied `grep -r x .` in a worktree that does
        not hold the gitignored data, and six `git diff A..B -- .`."""
        primary, wt = self.worktree()
        for root in (primary, wt):
            self.lists(root, forbid_read=["data/private"])

        def both(cmd):
            return [hook_verdict("evaluator", "Bash", {"command": cmd}, "", r)
                    for r in (primary, wt)]
        for cmd, want in (
                ("grep -rn x .", ["deny", "allow"]),
                ("grep -rn x", ["deny", "allow"]),
                ("grep -rn x data", ["deny", "allow"]),
                ("grep -rn x --include='*.py' .", ["allow", "allow"]),
                ("grep -rn x --exclude-dir=private .", ["allow", "allow"]),
                ("cp -r . src/copy", ["deny", "logged"]),
                (f"grep -rn x {primary}", ["deny", "deny"])):
            self.assertEqual(both(cmd), want, cmd)
        self.assertEqual(hook_verdict("evaluator", "Grep", {
            "pattern": "x", "file_path": "src/a.py"}, "", primary), "allow")
        run = lambda c: subprocess.run(c, shell=True, cwd=primary, check=True,
                                       capture_output=True)
        run("git init -q && git config user.name t && git config user.email "
            "t@t && echo data/ > .gitignore && git add -A && git commit -qm a")
        self.assertEqual(both("git diff HEAD -- .")[0], "allow")
        run("git add -f data && git commit -qm b && git rm -rq --cached data "
            "&& git commit -qm c")
        self.assertEqual(both("git diff HEAD -- .")[0], "deny")   # it held it

    def test_it_binds_every_role(self):
        for role in ("strategist", "planner", "evaluator"):
            self.assertEqual(self.decide("Bash", {"command": "head "
                                                  "bench/train.py"}, role),
                             "deny", role)

    def test_a_forbid_write_path_is_denied_not_logged(self):
        self.goal(forbid_write=["bench/train.py", "configs/*"])
        b, r = "configs/,src/", self.root
        self.assertEqual(self.decide("Bash", {"command":
                                              "echo x >> bench/train.py"},
                                     boundary=b), "deny")
        self.assertEqual(self.decide("Write", {"file_path":
                                               f"{r}/configs/base.json"},
                                     boundary=b), "deny")   # in Boundary
        self.assertEqual(self.decide("Write", {"file_path": f"{r}/src/a.py"},
                                     boundary=b), "allow")

    def test_a_forbid_write_entry_holds_in_every_tree_and_case(self):
        """preview.15: the target was lowercased and the entry was not
        (`docs/SPEC.md` held nothing), and from a worktree the primary
        tree's data was "outside the repo"."""
        primary, wt = self.worktree()
        for root in (primary, wt):
            self.lists(root, forbid_write=["docs/SPEC.md", "data/private",
                                           "/srv/Owner"])
        for role in ("planner", None):
            for tool, tin in (
                    ("Write", {"file_path": f"{wt}/docs/SPEC.md"}),
                    ("Write", {"file_path": f"{primary}/data/private/b"}),
                    ("Bash", {"command": "echo x >> docs/SPEC.md"}),
                    ("Bash", {"command": f"rm -rf {primary}/data/private"}),
                    ("Bash", {"command": "echo x > /srv/Owner/a"})):
                self.assertEqual(hook_verdict(role, tool, tin, None, wt),
                                 "deny", (role, tin))
            self.assertEqual(hook_verdict(
                role, "Bash", {"command": "cp a /tmp/data/private"}, None,
                wt), "allow")


class TestHookUnderOtherClis(unittest.TestCase):
    """The one hook, called the way Cursor and agy call it (a process,
    `--via`)."""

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
        r = self.run_hook(self.cursor("List", file_path="x"), via="cursor")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "{}"))
        r = self.run_hook(self.cursor("RecordScreen", what="all"),
                          via="cursor")
        self.assertEqual(r.returncode, 2)
        self.assertIn('RecordScreen: (unmapped tool) {"what": "all"}',
                      (self.root / "logs" / "denials.log").read_text())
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
        for call, role, want in (
                (self.agy("run_command",
                          CommandLine="echo x > Architecture.md"), None,
                 "deny"),
                (self.agy("run_command", CommandLine="git commit -m x"),
                 None, "deny"),
                # a relative target under its Cwd is decided there
                (self.agy("run_command", CommandLine="echo x > notes.txt",
                          Cwd="/tmp/cdd-x"), None, "ask"),
                (self.agy("write_file", Path=str(self.root / "Plan.md"),
                          Content="x"), None, "deny"),
                (self.agy("edit_file", Path=str(self.root / "src" / "a.py"),
                          Target="a", Replacement="b"), None, "ask"),
                (self.agy("view_file", AbsolutePath="/etc/hostname"), None,
                 "ask"),
                (self.agy("read_file", path=str(self.root / "Plan.md")),
                 None, "ask"),
                (self.agy("delete_file", path=str(self.root / "goal.json")),
                 None, "deny"),
                (self.agy("browser_click_element"), None, "deny"),
                (self.agy("write_file", Content="no path"), None, "deny"),
                (self.agy("write_file", Path=str(self.root / "Plan.md")),
                 "", "ask")):
            kw = {} if role is None else {"role": role}
            self.assertEqual(said(self.run_hook(call, via="agy", **kw)),
                             want, call)
        log = (self.root / "logs" / "denials.log").read_text()
        self.assertIn("Architecture.md", log)

    def test_agy_runs_it_from_the_agents_directory(self):
        (self.root / ".agents").mkdir()
        payload = {"toolCall": {"name": "write_file", "args": {
            "Path": "Plan.md"}}}                     # no workspacePaths
        r = self.run_hook(payload, via="agy", cwd=self.root / ".agents")
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        self.assertTrue((self.root / "logs" / "denials.log").exists())


class TestTranscriptsGoToThePrimaryTree(unittest.TestCase):
    """archive_transcript.py: a worktree session's trace lands in the
    primary tree's journal/traces/."""

    def test_a_worktree_session_archives_into_the_primary_journal(self):
        base = Path(tempfile.mkdtemp(prefix="cdd-tr-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        primary, wt = base / "primary", base / "wt"
        primary.mkdir()
        subprocess.run("git init -q && git -c user.name=t -c user.email=t@t "
                       "commit -q --allow-empty -m init && git worktree add "
                       "-q ../wt -b loop", shell=True, cwd=primary,
                       capture_output=True)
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


class TestInteractive(unittest.TestCase):
    """preview.14 (journal/retro-20261210.md, problems 3 and 4): the
    user's own session -- [init], the Ask phase, [retro] -- is held to
    what they forbade, in Goal.md or for the project in
    .claude/cdd.json, and to nothing else."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.makedirs(os.path.join(self.root, ".claude"))

    def project(self, **forbid):
        Path(self.root, ".claude", "cdd.json").write_text(json.dumps(forbid))

    def decide(self, tool, tin, role=None, raw=None):
        return hook_verdict(role, tool, tin, None if role is None else "",
                            self.root, raw)

    def path(self, rel):
        return {"file_path": os.path.join(self.root, rel)}

    def test_with_nothing_forbidden_it_is_unrestricted(self):
        for tool, tin in (("Write", self.path("Goal.md")),
                          ("Write", self.path(".claude/settings.json")),
                          ("Bash", {"command": "git push"}),
                          ("Read", self.path("data/a.txt"))):
            self.assertEqual(self.decide(tool, tin), "allow", tin)
        self.assertEqual(self.decide(None, None, raw="not json"), "allow")

    def test_the_projects_own_lists_hold_it(self):
        self.project(forbid_read=["data", "private"],
                     forbid_write=["data"], forbid_text=["curl "])
        D, A = "deny", "allow"
        for tool, tin, want in (
                ("Read", self.path("data/a.txt"), D),
                ("Bash", {"command": "cat private/p1.json"}, D),
                ("Grep", {"pattern": "x", "path": "data"}, D),
                ("Bash", {"command": "python3 src/run.py data/a.pdf"}, A),
                ("Bash", {"command": "ls src"}, A),
                ("Write", self.path("data/report.tar"), D),
                ("Bash", {"command": "echo x > data/y"}, D),
                ("Bash", {"command": "curl https://example.com"}, D),
                # the matrix is not applied: the human supervises
                ("Write", self.path("src/a.py"), A),
                ("Write", self.path("Architecture.md"), A),
                ("Write", self.path(".claude/x.md"), A),
                ("Bash", {"command": "git commit -m x && git push"}, A),
                # a [retro] reads the transcripts; a loop role does not
                ("Read", self.path("journal/traces/s.jsonl"), A)):
            self.assertEqual(self.decide(tool, tin), want, tin)
        self.assertEqual(self.decide(
            "Read", self.path("journal/traces/s.jsonl"), "evaluator"), D)
        # a call it cannot parse is the user's own, never a denial
        self.assertEqual(self.decide(None, None, raw="not json"), A)
        self.assertEqual(self.decide(None, None, raw="[1]"), A)
        log = Path(self.root, "logs", "denials.log").read_text()
        self.assertIn("\tinteractive\tThe project forbids reading `data`",
                      log)

    def test_the_calls_that_write_the_lists_may_name_the_text(self):
        self.project(forbid_text=["curl "])
        for tool, tin in (
                ("Edit", {**self.path("Goal.md"), "old_string": "curl ",
                          "new_string": "wget "}),
                ("Write", {**self.path(".claude/cdd.json"),
                           "content": '{"forbid_text": ["curl "]}'}),
                ("Bash", {"command": "python3 .claude/driver/loop.py init "
                                     "--yes --forbid-text 'curl '"})):
            self.assertEqual(self.decide(tool, tin), "allow", tin)
        self.assertEqual(self.decide(
            "Write", {**self.path("notes.md"), "content": "curl x"}), "deny")

    def test_a_goal_adds_to_the_projects_lists_for_every_session(self):
        self.project(forbid_read=["data"])
        Path(self.root, "Goal.md").write_text(md_contract(
            "Goal", {"goal": "g", "forbid_read": ["bench/train.py"]}))
        for role in (None, "evaluator", "generator"):
            for rel in ("data/a.txt", "bench/train.py"):
                self.assertEqual(self.decide("Read", self.path(rel), role),
                                 "deny", (role, rel))
        self.assertEqual(hook.goal_forbid(self.root, also_write=True),
                         (["data", "bench/train.py"], [], []))

    def test_a_stat_with_a_width_is_still_a_summary(self):
        self.project(forbid_read=["bench"])
        for cmd, want in (
                ("git diff --stat=200 HEAD~1 -- bench", "allow"),
                ("git diff --stat HEAD~1 -- bench", "allow"),
                ("git show --stat=120,80 HEAD", "allow"),
                ("git diff HEAD~1 -- bench", "deny")):
            self.assertEqual(self.decide("Bash", {"command": cmd},
                                         "evaluator"), want, cmd)

    def test_an_audit_may_plant_in_a_copy_under_a_tmp_variable(self):
        """preview.14: the first loop on a project-level forbid_read was
        denied five times for `cp -r . $d/t` with d=$(mktemp -d /tmp/..)."""
        self.project(forbid_read=["private"])
        r = self.root
        os.makedirs(os.path.join(r, "private"))
        for cmd, want in (
                ("d=$(mktemp -d /tmp/plant.XXXXXX); cp -r . $d/t", "allow"),
                (f"d=$(mktemp -d) && cp -r {r}/. $d/ && cd $d", "allow"),
                (f"d=/tmp/h7 && rsync -a --exclude=.git {r}/ ${{d}}/",
                 "allow"),
                ("cp -r ./. /tmp/x", "allow"),
                ("d=$(mktemp -d /tmp/p.XXXX)\nplant(){ rm -rf $d/t; "
                 "cp -r . $d/t 2>/dev/null; (cd $d/t; ls); }", "allow"),
                ("cp -r . /tmp/x 2> /dev/null", "allow"),
                ("cp -r . src/copy 2>/dev/null", "deny"),
                # the copy stays guarded, through the variable too
                ("d=$(mktemp -d); cp -r . $d/t; cat $d/t/private/n.txt",
                 "deny"),
                # not /tmp, or not knowable: as before
                ("d=$(mktemp -d ./plant.XXXX); cp -r . $d/t", "deny"),
                ("d=$(mktemp -d -p /data); cp -r . $d/t", "deny"),
                ("d=/tmp/a; d=/data/b; cp -r . $d/t", "deny"),
                ("cp -r . $elsewhere/t", "deny"),
                ("cp -r private /tmp/p", "deny")):
            self.assertEqual(self.decide("Bash", {"command": cmd},
                                         "evaluator"), want, cmd)
        # the denial names every entry to leave out, the traces included
        hook_verdict("evaluator", "Bash", {"command": "cp -r . $x/t"}, "",
                     self.root)
        self.assertIn("--exclude=private --exclude=journal/traces",
                      Path(self.root, "logs", "denials.log").read_text())
