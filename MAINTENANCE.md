# Framework Maintenance

**This file applies only in this repo — the CDD framework source.**
Deployed projects never copy it. This repo is two things at once:

1. **The template** — `CLAUDE.md`, `.claude/`, `skills/` are the files
   projects copy.
2. **A CDD project about itself** — the product is the framework, and
   feedback from real projects drives its upgrades.

## The Improvement Loop

```
capture      →   review        →   decide   →   apply           →   version + ship
(journal/)       ([retro] all)    (user)       (Maintainer          (commit, tag,
                                                 session)             push)
```

### 1. Capture (continuous, zero ceremony)

Three inboxes, by input type:

| Input | Where |
|---|---|
| **Experience** — what worked / failed in real loops | `journal/` |
| **Ideas** — new capabilities, direction changes | `docs/inbox.md` |
| **Hotfixes** — template files patched in place in a deployed project | `journal/hotfixes/` |

- **Personal feedback:** append a dated entry to
  `journal/feedback-inbox.md` (format inside the file).
- **Project retros:** copy retro summaries — or whole loop journals
  with rich Feedback blocks — from any project into `journal/`,
  prefixed with the project name:

  ```bash
  cp ~/dev/ocrapp/journal/retro-20260712.md \
     journal/from-ocrapp-retro-20260712.md
  ```

- **Hotfixes: a live loop cannot wait for this repo.** When a project
  patches its own copy of `.claude/` or `skills/` to get unstuck, that
  fix exists ONLY there — it is code, not a journal entry, so nothing
  above captures it and the next deploy silently reintroduces the bug.
  Report it as a patch plus one line of why:

  ```bash
  cd ~/dev/ocrapp && git format-patch -1 <sha> \
     -o <framework-repo>/journal/hotfixes/
  ```

  Both v8.1.9 fixes were already live in a deployed project days before
  this repo heard about them, and only because a retro happened to
  mention the commit hashes in prose. Patching a project's template
  files is still not the fix (see *Upgrading a Deployed Project*) — it
  is the emergency, and this is how the emergency gets home.

### 2. Review — `[retro] all`

Run `[retro] all` in this repo. The Coach reads everything in
`journal/` — imported project retros, `feedback-inbox.md`, and any
patches in `hotfixes/` — looks
for cross-project patterns ("Boundary overreach flagged in 3 of 4
projects"), and writes recommendations to `journal/retro-YYYYMMDD.md`.

### 3–4. Decide + Apply — Maintainer session

When the user asks to apply accepted recommendations (or requests any
direct framework edit), the agent acts as the **Framework Maintainer**:

- Full write authority over ALL template files: `CLAUDE.md`,
  `.claude/rules/`, `skills/`, `README.md`. The project phase-authority
  matrix does NOT restrict maintenance sessions in this repo.
- Core Principles still bind: the smallest change that addresses the
  logged feedback, surgical edits, assumptions stated first.
- Every change must trace to a journal entry, an inbox item, or an
  explicit user request — cite it in the commit message. The user's
  commands are five (`[init]`, `[discuss]`, `[pair]`, `[loop]`,
  `[retro]`); a sixth must be demanded by a retro, not anticipated.
- **Replay a hook change over real commands before it ships**
  (8.4.0-preview.15): the tool inputs in a project's
  `journal/traces/*.jsonl`, through the old and the new hook, and read
  every verdict that changed. Inputs only, never a tool's output.
- **Rules state the rule; the register keeps the why** (8.1.21). A
  rule file or agent file carries the imperative, what the driver does
  about it, and at most a pointer. No version tags, no dates, no
  incident narrative, no journal citation in template text — those go
  to `docs/loop-orchestration-design.md` §17 (one entry per rule) and
  to the commit message. Code is the exception: a comment in
  `loop.py` or the hook keeps the incident beside the line it explains. The always-loaded set (`CLAUDE.md` + every
  `.claude/rules/*.md`) is read by EVERY session; in one deployment it
  was ~15,000 words × 660 sessions.
- **Tests follow the same split** (8.4.0-preview.5): the suite is
  `.claude/driver/tests/`, one file per component, each class and test
  named for the behaviour it holds; the incident goes to the commit
  message. A hook verdict is a line of `tests/hook_corpus.json`, not a
  test method. A new case for a function that already has a table is a
  row in that table.
- **Word caps, checked before a release** (8.1.21):
  `wc -w CLAUDE.md .claude/rules/*.md .claude/agents/*.md
  skills/*/SKILL.md` (`TestDocsTruth` in `.claude/driver/tests/` checks
  them). Each rule file ≤ 1,200 words, except `loop-protocol.md` ≤ 2,000 and
  `task-ticket-format.md` ≤ 1,550 (raised from 1,500 in 8.2.1 for the
  one-Trial-per-decision rule); `CLAUDE.md` ≤ 1,200; each agent file
  ≤ 1,000 except `cdd-evaluator.md` ≤ 2,000 (1,850 until
  8.4.0-preview.7, which added Mode 7);
  `skills/mode-loop/SKILL.md`
  ≤ 3,500, every other `skills/*/SKILL.md` ≤ 2,000. A rule that needs more
  words than the cap allows is two rules, or one rule and a register
  entry. Growing a cap is a release decision, named in the commit.

### 5. Version + ship

- **Bump the version** everywhere it appears: README title and its
  upgrade `git diff` line, `CLAUDE.md` header, and the `version:`
  frontmatter of any skill touched. There is no Version History
  section (removed in 8.1.17): git history is the changelog, so the
  commit message and the tag carry what a release changed.
  - Patch (8.1.x): rule tightening, skill edits, doc clarifications,
    driver/hook fixes.
  - Major (x.0): new/removed modes, pipeline or file-structure changes.
- **Commit** with a detailed message (git is the changelog), citing the
  motivating feedback.
- **Regenerate the manifest** (v8.1.20): `python3 .claude/driver/loop.py
  manifest` writes `.claude/driver/manifest.json` — the version and a
  sha256 per template file — and it ships with the release. A deployed
  tree compares its copy against it and reports `8.1.20+local(2: …)` in
  `status`, in the journal and as a `template_drift` event, so a
  hot-patch that never came home is visible where the loop runs. Run it
  after the version bump and before the commit.
- **CLI contract** (8.2.2): `bash .claude/driver/cli_contract.sh` after
  every Claude Code CLI upgrade and before a release that touches
  `claude()` or `.claude/settings.json`. It exercises, for real and for
  under a dollar, the CLI behaviours the driver depends on: hook exit
  codes, `onFailure`, `--max-budget-usd`, `--disallowedTools`. 8.3.0:
  `cli_contract.sh cursor` and `cli_contract.sh agy` do the same for
  the other CLIs a role can run on (the shipped hook wiring, denials,
  fail-closed on a broken hook, stdin, the result envelope) — after
  their upgrades and before a release touching `other_cli()`,
  `session_result()` or the hook's `--via` path. A new tool name in
  either CLI is denied until it is added to the hook's maps.
- **Tag the release:** `git tag v8.1.10` — so projects can diff tags to
  see exactly what to re-copy. Tags are lightweight, so
  `--follow-tags` skips them: push each by name.
- **Housekeeping:** move processed journal files to `journal/archive/`;
  delete processed entries from `feedback-inbox.md` and
  `docs/inbox.md`.
- Push: `git push --follow-tags` (user runs or confirms).

## Upgrading a Deployed Project

```bash
cd <framework-repo>
git diff v8.1.9..v8.1.10 -- CLAUDE.md .claude/ skills/
# re-copy the changed files into the project, then commit there:
#   docs: upgrade CDD 8.1.9 → 8.1.10
```

Never patch template files inside a project — fix here, re-copy there.
A project's own settings live outside the template and survive every
upgrade: `.claude/settings.json`, `.claude/driver/notify.sh`,
`.claude/cdd.json` (8.3.0), `.cursor/hooks.json`, `.agents/hooks.json`.

## Meta vs Template Files

| Meta (this repo only, never copied) | Template (copied to projects) |
|---|---|
| `MAINTENANCE.md`, `Concept.md`, `journal/`, `docs/`, `.gitignore` | `CLAUDE.md`, `.claude/`, `skills/` |

`README.md` is both: the framework's public doc and this repo's README.

**`journal/` is gitignored HERE** (v8.1.9). In this repo the journal is
raw *input* to maintenance — imported project retros, personal
feedback, hotfix patches — not something the framework ships, and it
carries other projects' internal detail. It stays on the maintainer's
machine; what leaves this repo is the change it motivated, with the
journal file cited by name in the commit message and in the code
comment that traces to it.

This does NOT change the template rule: in a deployed project
`journal/*.md` is committed and persistent (`governance.md` §6) — it is
that project's own record, and `[retro]` reads it there.
