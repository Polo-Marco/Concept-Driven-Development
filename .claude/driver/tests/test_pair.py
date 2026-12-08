"""[pair]: the user and one session change the tree together
(8.4.0-preview.10). The driver opens and closes the session; the hook
holds it; one audit reads what it committed."""
import json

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
