"""What the prose says that a machine can hold it to."""
import re
import unittest

from harness import HERE, HOOK


class TestLoopModeHasNoAskPhase(unittest.TestCase):
    """v8.1.8: the mode skills are 7.0-era and open with an INTERACTIVE
    Ask phase ending in "STOP. Loop until the user says 'proceed to
    spec'" -- an instruction a headless loop Planner cannot follow and
    cannot safely ignore. Nobody knew what it did when it read one,
    because the only harness that could find out (the toy) copied no
    skills/ at all (journal/retro-20260731-toy-816.md, problem 5).

    The rule lives in cdd-planner.md, which the loop Planner always
    reads; every skill that still tells someone to halt must point at
    it, or a model reading the skill top-down hits the contradiction
    with nothing to resolve it."""

    REPO = HERE.parent.parent
    RULE = "In loop mode there is no Ask phase and no halt"

    @staticmethod
    def flat(path):
        """One line, single-spaced -- these files wrap at 72 columns, so
        a cross-reference is routinely split across two lines."""
        return " ".join(path.read_text().split())

    def test_the_planner_states_the_rule(self):
        self.assertIn(self.RULE,
                      self.flat(self.REPO / ".claude" / "agents"
                                / "cdd-planner.md"))

    def test_every_halting_skill_points_at_it(self):
        for skill in sorted((self.REPO / "skills").glob("mode-*/SKILL.md")):
            text = self.flat(skill)
            if not re.search(r"\*\*(?:Step \d+: )?Halt", text):
                continue                    # nothing to halt for
            self.assertIn(self.RULE, text,
                          f"{skill.parent.name} tells the Planner to "
                          f"halt and never says what loop mode does "
                          f"instead")

    def test_the_scaffolders_deploy_what_the_readme_promises(self):
        """A smoke test that copies less than a deployment proves the
        driver, not the framework."""
        for sh_name in ("toy_project.sh", "toy_experiment.sh"):
            src = (HERE / sh_name).read_text()
            for part in ('"$FW/.claude"', '"$FW/skills"', '"$FW/CLAUDE.md"'):
                self.assertIn(part, src, f"{sh_name} does not copy {part}")


class TestPlannerGoalTypeMapping(unittest.TestCase):
    """v8.1.5: `phase_plan()` prompts the Planner with a goal TYPE --
    "the mode skill for goal type 'experiment'" -- and cdd-planner.md
    told it to load `skills/mode-*/SKILL.md`. Only `mode-loop/SKILL.md`
    knows that `experiment` maps to `mode-modify`, and that file is the
    interactive Ask-phase skill, which a headless Planner never reads.

    Observed 2026-07-30, first experiment toy run: the Planner ran
    `find . -iname "*mode-experiment*"`, got nothing, and compensated by
    reading loop.py and enforce_authority.py in full to re-derive the
    driver's contract from source. The mapping is now stated where the
    Planner actually reads it, and these two cases keep it honest: every
    goal type the loop accepts is mapped, and every skill the mapping
    names exists on disk.
    """

    REPO = HERE.parent.parent
    PLANNER = REPO / ".claude" / "agents" / "cdd-planner.md"
    # the goal types [loop] accepts, per CLAUDE.md and mode-loop/SKILL.md
    GOAL_TYPES = ("build", "modify", "experiment", "migrate", "merge")

    def mapping(self):
        rows = re.findall(r"^\| `([a-z]+)` \| (.+?) \|$",
                          self.PLANNER.read_text(), re.M)
        return dict(rows)

    def test_every_goal_type_the_loop_accepts_is_mapped(self):
        table = self.mapping()
        for t in self.GOAL_TYPES:
            self.assertIn(t, table,
                          f"cdd-planner.md maps no mode skill for goal "
                          f"type {t!r}; the driver names the type and "
                          f"nothing else tells the Planner what to load")

    def test_every_skill_the_mapping_names_exists(self):
        named = set(re.findall(r"skills/(mode-[a-z]+)/SKILL\.md",
                               self.PLANNER.read_text()))
        self.assertTrue(named, "the mapping names no skill at all")
        for s in sorted(named):
            self.assertTrue((self.REPO / "skills" / s / "SKILL.md").exists(),
                            f"cdd-planner.md points the Planner at "
                            f"skills/{s}/SKILL.md, which does not exist")


class TestDocsTruth(unittest.TestCase):
    """8.2.3: the two things about the prose a machine can hold it to.

    The 2026-10-29 audit found the rule files naming a gate count the
    code did not run and behaviours the hook did not enforce. A sentence
    cannot be tested; a function it names can, and so can its length.
    """

    REPO = HERE.parent.parent
    PROSE = ["CLAUDE.md", "README.md", ".claude/rules", ".claude/agents",
             "skills"]
    # MAINTENANCE.md, "Word caps".
    CAPS = {"CLAUDE.md": 1200,
            ".claude/rules/loop-protocol.md": 2000,
            ".claude/rules/task-ticket-format.md": 1550,
            ".claude/agents/cdd-evaluator.md": 1850,
            "skills/mode-loop/SKILL.md": 3500}
    DEFAULT_CAPS = {".claude/rules": 1200, ".claude/agents": 1000,
                    "skills": 2000}

    def files(self):
        out = []
        for entry in self.PROSE:
            path = self.REPO / entry
            if path.is_dir():
                out += sorted(path.rglob("*.md"))
            elif path.exists():       # a fresh deployment has no README
                out.append(path)
        return out

    def test_protocol_names_existing_functions(self):
        defined = set(re.findall(r"^def (\w+)", (HERE / "loop.py").read_text(),
                                 re.M))
        defined |= set(re.findall(r"^def (\w+)", HOOK.read_text(), re.M))
        missing = []
        for f in self.files():
            for name in set(re.findall(r"`(\w+)\(\)`", f.read_text())):
                if name not in defined:
                    missing.append(f"{f.relative_to(self.REPO)}: {name}()")
        self.assertEqual(missing, [])

    def test_word_caps(self):
        over = []
        for f in self.files():
            rel = str(f.relative_to(self.REPO))
            cap = self.CAPS.get(rel) or next(
                (c for d, c in self.DEFAULT_CAPS.items()
                 if rel.startswith(d + "/")), None)
            if cap is None:
                continue
            n = len(f.read_text().split())
            if n > cap:
                over.append(f"{rel}: {n} words, cap {cap}")
        self.assertEqual(over, [])

    def test_the_loop_generator_is_not_told_to_commit(self):
        gen = (self.REPO / ".claude/agents/cdd-generator.md").read_text()
        self.assertIn("NEVER run git", gen)
        proto = (self.REPO / ".claude/rules/generator-protocol.md"
                 ).read_text()
        self.assertIn("In loop mode the driver", proto)

