#!/usr/bin/env python3
"""CDD PreToolUse hook: enforce phase authority mechanically.

Reads the tool call from stdin (Claude Code PreToolUse JSON), decides
allow/deny from the session's CDD role, and exits:
  0 = allow;  2 = DENY (stderr message is shown to the agent).

8.3.0: two more CLIs call it, each wired in its own file and naming
itself with `--via`:
  --via cursor   `.cursor/hooks.json`, `"failClosed": true`. Same input
                 shape as Claude's; the shell tool is `Shell`. An allow
                 must print a JSON object, or failClosed blocks it.
  --via agy      `.agents/hooks.json`. Input is `toolCall.name/args`;
                 the answer is `{"decision": "deny" | "ask"}` on stdout.
                 No CLAUDE_PROJECT_DIR: the root is the payload's
                 workspace.
Under either, a tool the hook cannot map is DENIED for a loop role.

Role is set by the loop driver via env var CDD_ROLE
(strategist | planner | generator | evaluator). Generator dispatches also
set CDD_BOUNDARY (comma-separated path prefixes, relative to repo
root). Interactive sessions have no CDD_ROLE: the matrix does not apply
to them — the human is the supervisor there — but the user's forbid
lists do (preview.14, hold_interactive()). This hook is defense-in-depth
for AUTONOMOUS sessions, not a sandbox; keep the VM itself contained.

Motivated by journal/from-tcocrai-retro-20260713-2.md defect #2:
"the framework's authority matrix is prose in a prompt."

Bash coverage is DELIBERATELY INCOMPLETE (v8.1)
-----------------------------------------------
`Write`/`Edit` calls carry an explicit file_path, so those are decided
exactly. Shell commands do not, so `bash_write_targets()` extracts the
write targets of the forms a model reaches for by accident — redirects,
tee, sed -i, mv/cp/install, rm, dd, truncate — and runs each through the
same role decision as `Write`.

8.4.0-preview: a shell write is DENIED only when it hits a core file, a
protected file or the machinery, or is a git write. Any other shell write
the matrix would refuse (outside a Boundary, an Evaluator writing besides
its two files) is LOGGED to logs/bash-writes.log and allowed: across the
retros the shell scan blocked about five real breaches and about thirty
legitimate commands, seven of which killed an audit. The Evaluator's
git-diff and mtime checks, and restore_tree() after every audit, catch
what is logged here.

It does NOT and CANNOT cover interpreter escapes (`python3 -c`,
`perl -e`), heredocs, variable/command expansion, `base64 -d`, or an
`xargs` chain. A shell is Turing-complete; a pattern matcher is not.
The goal is to stop the accidental breach, not the adversarial one —
adversarial containment is the VM plus the worktree
(`.claude/rules/loop-protocol.md`). Do not grow this into a shell
parser; if a role needs real confinement, confine the process.
"""
import datetime
from zoneinfo import ZoneInfo
import json
import os
import re
import shlex
import sys

# What the current call was trying to do, for the denial log. Set by
# main() before any decision is taken.
CALL_SUMMARY = ""

# 8.3.0: which CLI called (`--via cursor|agy`); "" is Claude Code.
VIA = ""


def clock_tz():
    """v8.1.17: one clock everywhere. 8.3.0: the project's own --
    `.claude/cdd.json` "timezone", else the system's. It was hard-wired
    to Asia/Taipei, the maintainer's zone."""
    root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
    try:
        with open(os.path.join(root, ".claude", "cdd.json")) as fh:
            return ZoneInfo(json.load(fh)["timezone"])
    except Exception:
        return None                 # datetime.now(None).astimezone()


def log_denial(msg: str, net: str = "-", token: str = "-") -> None:
    """Leave a trace of the denial where the driver and user can find it.

    v8.1.9: `deny()` wrote to the agent's stderr and exited 2, and
    nothing else. A denial was therefore invisible in `events.jsonl`,
    so diagnosing one — a real breach or a hook false positive — meant
    digging through a session transcript. That is what the 2026-08-02
    `2>&1` false positive cost: a killed Evaluator audit and a paid
    re-run before anyone could see why (see
    journal/from-aibench-retro-20260802.md, problem 2a).

    `logs/` is gitignored runtime output and is writable by every role,
    so logging here does not make the hook a writer of anything it
    guards. Best-effort by design: a hook that crashed while logging
    would fail OPEN, which is strictly worse than not logging.
    """
    try:
        root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
        if not os.path.isdir(root):
            return                     # not a real tree: leave no litter
        d = os.path.join(root, "logs")
        os.makedirs(d, exist_ok=True)
        tz = clock_tz()
        stamp = (datetime.datetime.now(tz) if tz else
                 datetime.datetime.now().astimezone()
                 ).isoformat(timespec="seconds")
        # v8.1.16: ONE LINE PER RECORD. A multi-line Bash command put
        # its newlines into the log, and the driver's denials_seen()
        # counts lines -- so one denial of a three-line batch was
        # reported as three (journal/from-agentrl-retro-20260902.md,
        # problem 9).
        summary = CALL_SUMMARY[:300].replace("\n", "\\n")
        # v8.1.18: a denial names the NET that fired and the TOKEN it
        # matched, and a command the 300-char summary truncates is kept
        # whole in logs/denials/<stamp>.txt. Thirteen denials in one
        # deployment and six in another could not be classified after
        # the fact -- true positive or hook defect -- because the log
        # held a cut command and a generic message
        # (journal/retro-20261015-cross-project.md, A5: STAGES problem
        # 8, DF problem 2). The first four tab-separated fields are
        # unchanged, so the driver's denials_seen() still counts records.
        full = "-"
        if len(CALL_SUMMARY) > 300:
            fd = os.path.join(d, "denials")
            os.makedirs(fd, exist_ok=True)
            full = os.path.join("logs", "denials",
                                stamp.replace(":", "") + ".txt")
            with open(os.path.join(root, full), "w") as fh:
                fh.write(CALL_SUMMARY)
        with open(os.path.join(d, "denials.log"), "a") as fh:
            fh.write(f"{stamp}\t{os.environ.get('CDD_ROLE', '-')}\t"
                     f"{msg}\t{summary}\tnet={net} token={token}\t"
                     f"full={full}\n")
    except Exception:
        pass


def deny(msg: str, net: str = "-", token: str = "-") -> None:
    log_denial(msg, net, token)
    text = (f"CDD authority: DENIED. {msg} "
            f"(role={os.environ.get('CDD_ROLE')}; see "
            f".claude/rules/phase-authority.md). If this blocks your "
            f"ticket, STOP and report — do not work around it.")
    if VIA == "agy":
        # agy reads its answer from stdout; a non-zero exit is "the hook
        # failed" -- blocked too, but the agent would not see why.
        print(json.dumps({"decision": "deny", "reason": text}))
        sys.exit(3)                     # run() turns this into exit 0
    print(text, file=sys.stderr)
    sys.exit(2)


# 8.3.0: other CLIs' tools, in Claude's terms. A name in READ_ONLY is
# allowed; one mapped here is decided as the Claude tool it names; any
# other name is denied to a loop role (fail closed: a tool nobody has
# looked at may write). Names measured with cli_contract.sh, Cursor
# 2026.12.01 and agy 1.5.21.
SHELL_TOOLS = {"Shell": ("command", "cwd"),
               "run_command": ("CommandLine", "Cwd")}
WRITE_TOOLS = {
    # Cursor writes edits through `Write` and deletes through `Delete`.
    "StrReplace": "Edit", "Delete": "Write", "EditNotebook": "NotebookEdit",
    "write_file": "Write", "write_to_file": "Write", "edit_file": "Edit",
    "replace_file_content": "Edit", "multi_replace_file_content": "Edit",
    "sed_file": "Edit", "notebook_edit": "NotebookEdit",
    "delete_file": "Write",
}
PATH_KEYS = ("file_path", "notebook_path", "target_notebook", "path",
             "Path", "TargetFile", "AbsolutePath", "FilePath", "File",
             "NotebookPath")
READ_ONLY = {
    # Cursor
    "Read", "Grep", "Glob", "LS", "List", "ListDir", "ReadLints",
    "SemanticSearch",
    "CodebaseSearch", "FileSearch", "WebSearch", "WebFetch", "Fetch",
    "TodoWrite", "ReadFile",
    # agy
    "view_file", "view_file_outline", "view_code_item", "list_dir",
    "grep_search", "find_by_name", "codebase_search", "command_status",
    "read_terminal", "read_url_content", "search_web", "read_resource",
    "list_resources", "wait", "wait_5_seconds", "finish", "ask_question",
    "list_permissions",
    # agy under gemini-4-hydrogen reads with `read_file` (14 denials in
    # the 8.3.0 toy run's four audits, every one a read)
    "read_file", "list_directory",
}
CLAUDE_TOOLS = ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit")

# 8.4.0-preview.2: tools that read a file's CONTENT, and (preview.15) the
# ones that list names. Goal.md's `forbid_read` is checked against both
# and against the shell; `forbid_text` against any tool's input.
CONTENT_READ_TOOLS = {
    "Read", "Grep", "NotebookRead", "ReadFile", "view_file",
    "view_file_outline", "view_code_item", "grep_search", "read_file",
}
LISTING_TOOLS = {"Glob", "LS", "List", "ListDir", "list_dir",
                 "list_directory", "find_by_name"}
GIT_READERS = {"show", "diff", "log", "blame", "cat-file", "grep"}
GIT_SUMMARY = {"--stat", "--shortstat", "--numstat", "--name-only",
               "--name-status", "--quiet", "--exit-code", "--dirstat"}
CONTRACT = re.compile(r"^##[ \t]+Contract[ \t]*\n(?:(?!^##[ \t]).)*?"
                      r"^```json[ \t]*\n(.*?)^```", re.M | re.S)


def trees(root: str) -> tuple:
    """Every spelling of this project's root: as given, with symlinks
    resolved, and -- from a linked worktree -- the primary tree, which
    holds the project's untracked data."""
    out = [os.path.normpath(root), os.path.realpath(root)]
    try:
        with open(os.path.join(root, ".git")) as fh:
            m = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/", fh.read())
        out += [m.group(1)] if m else []
    except (OSError, ValueError):
        pass                            # the primary tree, or no git at all
    return tuple(dict.fromkeys(out))


def project_path(p: str, root: str, cwd=None) -> tuple:
    """(tree, path relative to it), or ("", absolute path) outside the
    project. A word with an unresolved `$` is compared by how it ends."""
    if "$" in p:
        return "", "/" + p.lstrip("/")
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(root if cwd in (None, "?") else
                         os.path.join(root, cwd), p)
    p = os.path.normpath(p)
    for tree in trees(root):
        if p == tree:
            return tree, "."
        if p.startswith(tree.rstrip("/") + "/"):
            return tree, p[len(tree.rstrip("/")) + 1:]
    return "", p


def forbid_entry(e: str, root: str) -> str:
    """One entry of a forbid list, written as the paths it is compared
    with are: relative to the project, absolute only outside it.

    preview.15 (journal/retro-20261217-twaiocrv2.md, problem 7.3): the
    path a call reads was made relative and the entry was not, so an
    entry the user spelled `<project>/data/private` held NOTHING --
    `cat`, Read, Grep, in every session -- while `init` printed that the
    hook held it. One project spelled each directory four ways to be
    sure. `dir/*` is `dir`: what is under it, and itself."""
    e = re.sub(r"(?:/\*{1,2})+/?$", "", e.strip()) or e.strip()
    return project_path(e, root)[1]


def goal_forbid(root: str, also_write: bool = False) -> tuple:
    """(forbid_read, forbid_text[, forbid_write]): the project's own
    lists (`.claude/cdd.json`) and then Goal.md's Contract, each []
    when absent.

    preview.14 (journal/retro-20261210.md, problems 3 and 4): the lists
    lived only in Goal.md, so nothing held them while a project was
    opened, between two goals, or after a sign-off archived the file --
    and what an agent may read is a fact about the project's data, not
    about one goal.
    """
    try:
        with open(os.path.join(root, "Goal.md")) as fh:
            m = CONTRACT.search(fh.read())
        d = json.loads(m.group(1)) if m else {}
    except (OSError, ValueError):
        d = {}
    try:
        with open(os.path.join(root, ".claude", "cdd.json")) as fh:
            proj = json.load(fh)
    except (OSError, ValueError):
        proj = {}
    both = [x if isinstance(x, dict) else {} for x in (proj, d)]

    def strs(k, paths=True):
        v = [x for src in both if isinstance(src.get(k), list)
             for x in src[k] if isinstance(x, str) and x.strip()]
        return list(dict.fromkeys(
            forbid_entry(y, root) if paths else y
            for x in v for y in (braces(x) if paths else [x])))
    out = strs("forbid_read"), strs("forbid_text", paths=False)
    return out + (strs("forbid_write"),) if also_write else out


def forbid_write_problem(target: str) -> str:
    """The user's `forbid_write` reaching `target` (preview.2), or "". A
    shell write outside the matrix is only LOGGED (S3); a path the user
    listed here is denied outright, by any role, through any tool --
    preview.15: in the primary tree too (from a worktree, where the data
    is), and whatever the case (`docs/SPEC.md` was compared with a
    lowercased target and held nothing)."""
    root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
    for f in goal_forbid(root, also_write=True)[2]:
        for p in dict.fromkeys((target, resolve(target)[1])):
            tree, t = project_path(p, root)
            if os.path.isabs(f) != bool(tree) \
                    and entry_named(t.lower(), [f.lower()]):
                return f"The project forbids writing `{f}` (forbid_write)"
    return ""


def strings_in(v) -> list:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s_ for x in v.values() for s_ in strings_in(x)]
    if isinstance(v, list):
        return [s_ for x in v for s_ in strings_in(x)]
    return []


def braces(g: str) -> list:
    """`**/{a,b}.md` -> each alternative. Code (a space, many groups) is
    not a path and is left alone."""
    m = re.search(r"\{([^{}]*)\}", g)
    return [g] if not m or g.count("{") > 3 or " " in g else [
        x for alt in m.group(1).split(",")
        for x in braces(g[:m.start()] + alt + g[m.end():])]


WILD = re.compile(r"[*?\[]")


def entry_named(t: str, entries: list) -> str:
    """The entry that `t` is, or is under. An entry may be a glob, whose
    `*` crosses `/` (`*private` is any path with a part ending so)."""
    import fnmatch
    parts = t.split("/")
    for f in entries:
        if t == f or t.startswith(f + "/"):
            return f
        if WILD.search(f) and any(
                fnmatch.fnmatchcase("/".join(parts[:i + 1]), g)
                for i in range(len(parts))
                for g in ((f, f[3:]) if f.startswith("**/") else (f,))):
            return f
    return ""


def copy_named(t: str, f: str) -> bool:
    """Does the absolute path `t`, outside the project, end in entry `f`
    or go on under it?"""
    parts = t.split("/")
    return any(entry_named("/".join(parts[i:]), [f])
               for i in range(1, len(parts)))


def expanded(tree: str, t: str, cap: int = 2000) -> list:
    """What the shell makes of a word with a glob in it: the paths there
    are, and the word itself (its literal part may already be under an
    entry)."""
    import glob
    import itertools
    if not WILD.search(t):
        return [t]
    base = glob.escape(tree.rstrip("/")) + "/" if tree else ""
    return [t] + [h[len(tree.rstrip("/")) + 1:] if tree else h for h in
                  itertools.islice(glob.iglob(base + t), cap)]


ON_DISK_CAP = 20000


def on_disk(d: str, f: str, under: str = ".") -> bool:
    """Is something entry `f` names, in the tree at `d`, under its
    directory `under`? (preview.15: a loop worktree does not hold the
    project's gitignored data, and `grep -r x .` there was denied for it
    ten times in one project.) An entry that begins with a wildcard
    names any depth, so it is looked for, nearest first; in a project
    too large to finish it counts as there."""
    import glob
    base = os.path.normpath(os.path.join(d, under))
    if not WILD.match(f):
        return any(h == base or h.startswith(base.rstrip("/") + "/")
                   for h in glob.iglob(os.path.join(glob.escape(d), f)))
    level, n = [base], 0
    while level:
        below = []
        for top in level:
            try:
                found = list(os.scandir(top))
            except OSError:
                continue
            n += len(found)
            for x in found:
                if entry_named(os.path.relpath(x.path, d), [f]):
                    return True
                if x.is_dir(follow_symlinks=False) and x.name not in (
                        ".git", ".venv", "venv", "node_modules"):
                    below.append(x.path)
            if n > ON_DISK_CAP:
                return under == "." and d == base
        level = below
    return False


def forbidden_path(token: str, forbid: list, root: str,
                   dirs: bool = False, copies: bool = False,
                   cwd=None, there=None) -> str:
    """The forbid_read entry `token` reaches, or "". With `dirs`, a
    directory reaches what is under it (a recursive grep), when it is
    there: `there(tree, entry, directory)`, on disk unless the caller
    reads something else. With `copies` (preview.7, A1), a path outside
    the project that ends in an entry (`/tmp/x/bench/train.py`, a copy
    of the tree) is that entry, and a directory outside it holding the
    entry reaches it."""
    there = there or on_disk
    inner = [f for f in forbid if not os.path.isabs(f)]
    outer = [f for f in forbid if os.path.isabs(f)]
    # `git show HEAD:bench/x.py`, `host:path`
    for part in dict.fromkeys([token] + token.split(":")):
        for p in braces(part.strip("'\"")):
            if not p:
                continue
            tree, word = project_path(p, root, cwd)
            mine = inner if tree else outer
            for t in expanded(tree, word):
                hit = entry_named(t, mine)
                if not hit and not tree and copies:
                    hit = next((f for f in inner if copy_named(t, f)
                                or (dirs and os.path.isdir(t)
                                    and on_disk(t, f))), "")
                if not hit and dirs:
                    hit = next((f for f in mine if (
                        t == "." or f.startswith(t + "/")
                        or (WILD.match(f) and os.path.isdir(
                            os.path.join(tree or "/", t))))
                        and there(tree or "/", f, t)), "")
                if hit:
                    return hit
    return ""


SEARCH_TEXT_KEYS = ("pattern", "Query", "query", "glob", "output_mode",
                    "type", "Includes", "regex")


def search_paths(args) -> list:
    """Where a search tool looks: its path argument under any CLI's name
    for it (preview.3: a Cursor Grep that named a file was read as a
    whole-tree search), else any argument that is a path."""
    if not isinstance(args, dict):
        return []
    keyed = [str(args[k]) for k in ("path", "SearchPath", "SearchDirectory",
                                    "target_directory", "directory", "dir",
                                    "file_path")
             if args.get(k)]
    return keyed or [x for k, x in args.items() if isinstance(x, str)
                     and k not in SEARCH_TEXT_KEYS
                     and x.startswith(("/", "./", "~"))]


def files_under(root: str, entry: str, cap: int = 5000) -> list:
    """The files under a forbid_read entry that is a directory
    (`journal/traces`), relative to the root, so a glob is tested against
    what it would actually match there."""
    out = []
    for tree in trees(root):
        for d, _, names in os.walk(os.path.join(tree, entry)):
            for n in names:
                out.append(os.path.relpath(os.path.join(d, n), tree))
                if len(out) >= cap:
                    return out
    return out


def glob_reaches(glob: str, forbid: list) -> bool:
    """Could a search filtered by `glob` read a forbid_read entry? A
    brace pattern is assumed to (no expansion here)."""
    import fnmatch
    parts = [x.strip() for x in re.split(r",(?![^{]*\})", glob) if x.strip()]
    pats = [x for p in parts for x in braces(p)]
    if any("{" in p or "}" in p for p in pats):
        return True                      # unbalanced: assume it reaches
    for f in forbid:
        for gl in pats:
            tail = gl[3:] if gl.startswith("**/") else gl
            if any(fnmatch.fnmatchcase(c, pat) for c in
                   (f, os.path.basename(f)) for pat in (gl, tail)) \
                    or fnmatch.fnmatchcase(gl, f):
                return True
    return False


def left_out(f: str, excl: list, root: str, cwd=None) -> bool:
    """Does an exclusion (`--exclude=`, `-x`, `:!path`) leave entry `f`
    out? A name with no `/` excludes it at any depth."""
    import fnmatch
    for p in excl:
        q = project_path(re.sub(r"(?:/\*{1,2})+/?$", "", p), root, cwd)[1]
        if entry_named(f, [q]) or fnmatch.fnmatchcase(f, q) or (
                "/" not in p.strip("/") and any(
                    fnmatch.fnmatchcase(part, p.strip("/"))
                    for part in f.split("/"))):
            return True
    return False


EXCLUDED = re.compile(r"^:(?:!|\^|\(exclude\))(.+)$")


def git_held(entries: list, root: str) -> str:
    """The first of these entries git has ever held, or "". A diff of the
    whole tree cannot show a path git never saw (preview.15: the
    project's data is gitignored, and `git diff A..B -- .` was denied
    for it in six audits). What git cannot answer counts as held."""
    import subprocess

    def held(fs):
        for q in (["ls-files"], ["rev-list", "-n", "1", "--all"]):
            try:
                r = subprocess.run(["git", "-C", root] + q + ["--"] + fs,
                                   capture_output=True, timeout=20)
            except Exception:
                return True
            if r.returncode or r.stdout.strip():
                return True
        return False
    if not entries or not held(entries):
        return ""
    return next((f for f in entries if held([f])), "")


# What takes the next word, tool by tool. One list for all of them read
# `cp -r -f data/x /tmp/y` and `rsync -x data/x /tmp/y` as naming no source
# (preview.16).
COPY_VALUE_OPTS = {
    "tar": {"-f", "--file", "-C", "--directory", "--exclude", "-T", "-X",
            "--files-from", "--exclude-from"},
    "cp": {"-t", "--target-directory"},
    "rsync": {"--exclude", "--include", "--exclude-from", "--include-from",
              "--files-from", "--filter", "-f", "-e", "-T"},
    "zip": {"-x", "-i"},
    "git": {"-o", "--output", "--prefix", "--format", "--remote"}}


def tar_packs(words: list) -> bool:
    """Does this `tar` write an archive, in any spelling: `cf`, `-czf`,
    `-c -f`, `--create`? preview.16: only the first was looked at, so
    `tar -cf /tmp/x.tar <a forbidden directory>` went through."""
    short = "".join(w for i, w in enumerate(words) if re.match(
        r"^-[A-Za-z]+$" if i else r"^-?[A-Za-z]+$", w))
    return bool(set(short) & set("cruA")) or any(
        w in ("--create", "--append", "--update", "--concatenate",
              "--catenate") for w in words)


def cp_into(words: list) -> bool:
    """Does this `cp` name its destination by an option, so that every
    other word is read?"""
    return any(re.match(r"^-[A-Za-z]*t$|^--target-directory\b", w)
               for w in words)


def copy_reach(exe: str, args: list, fr: list, user_fr: list,
               root: str, cwd=None) -> str:
    """The forbid_read entry a directory copy or archive would read, or
    "" (preview.7, A1).

    The preview.7 toy's goal review showed `tar cf - bench | tar xOf -`,
    `git archive HEAD bench`, `zip -r`, `rsync -a bench/ /tmp/bb` and
    `cp -r bench /tmp/bb` + `cat` all reading a forbid_read file the
    hook allowed: a reader was only seen when its argument WAS the file
    or under it. A copy or archive whose source is a directory holding
    an entry now reads it, unless it leaves the entry out (`--exclude`,
    `-x`, `:!path`) or copies the whole tree that holds it into /tmp --
    the copy an audit plants in, which `forbidden_path(copies=True)`
    then guards."""
    import fnmatch
    words = [w.strip("'\"") for w in args]
    excl, srcs, dest, into, base, i = [], [], "", "", "", 0
    if exe == "git":
        if not words or words[0] != "archive":
            return ""
        words, fr = words[1:], user_fr          # git cannot show the traces
    elif exe == "tar":
        if not tar_packs(words):
            return ""                   # its members are read: named below
        words[0] = "-" + words[0].lstrip("-") \
            if not words[0].startswith("--") else words[0]
    elif exe not in ("cp", "rsync", "zip", "7z", "find"):
        return ""
    if exe == "7z":
        if not words or words[0] not in ("a", "u"):
            return ""
        words = words[1:]
    pending = ""
    while i < len(words):
        w = words[i]
        i += 1
        if pending:
            if pending in ("--exclude", "-x"):
                excl.append(w)
                if exe == "zip":        # zip -x takes every pattern after it
                    while i < len(words) and not words[i].startswith("-"):
                        excl.append(words[i])
                        i += 1
            elif pending in ("-f", "--file", "-o", "--output"):
                dest = w
            elif pending in ("-C", "--directory"):
                base = os.path.join(base, w)
            elif pending in ("-t", "--target-directory"):
                into = w
            pending = ""
            continue
        if w.startswith("--exclude="):
            excl.append(w.split("=", 1)[1])
        elif w.startswith("-xr!") or w.startswith("-x!"):
            excl.append(w.split("!", 1)[1])
        elif re.match(r"^:(?:!|\^)", w):
            excl.append(w[2:])
        elif w.startswith(("--file=", "--output=")):
            dest = w.split("=", 1)[1]
        elif w.startswith("--target-directory="):
            into = w.split("=", 1)[1]
        elif w in COPY_VALUE_OPTS.get(exe, ()):
            pending = w
        elif exe == "tar" and re.match(r"^-C.|^--directory=", w):
            base = os.path.join(base, re.sub(r"^-C|^--directory=", "", w))
        elif exe == "tar" and re.match(r"^-[A-Za-z]+$", w):
            pending = "-f" if "f" in w else "-C" if w[-1] == "C" else ""
        elif exe == "cp" and re.match(r"^-[A-Za-z]+t$", w):
            pending = "-t"
        elif exe == "find" and w.startswith(("-", "(", "!")):
            break
        elif w == "-" or not w.startswith("-"):
            srcs.append(os.path.join(base, w))
    if exe in ("cp", "rsync"):
        if exe == "cp" and not any(re.match(r"^-[A-Za-z]*[rRa]", w)
                                   or w in ("--recursive", "--archive")
                                   for w in words):
            return ""                   # a file copy: named, or not read
        if into:
            dest = into
        elif len(srcs) > 1:
            srcs, dest = srcs[:-1], srcs[-1]
    if exe in ("zip", "7z"):
        srcs = srcs[1:]                 # the first is the archive
    names = []
    if exe == "find":
        rest = words[words.index(srcs[-1]) + 1:] if srcs else words
        if not any(x in ("-exec", "-execdir", "-ok") and not run_kind(
                rest[j + 1], rest[j + 2:], root)[0] and os.path.basename(
                rest[j + 1]) not in NOT_A_READ
                for j, x in enumerate(rest[:-1])):
            return ""
        names = [rest[j + 1] for j, x in enumerate(rest[:-1])
                 if x in ("-name", "-iname", "-path")]
        srcs = srcs or ["."]
    if exe == "git":
        srcs = srcs[1:] or ["."]        # the first is the tree-ish
    here = os.path.join(root, cwd) if cwd not in (None, "?") else root
    scratch = dest and dest != "-" and is_scratch(os.path.join(here, dest))
    for src in srcs:
        at = os.path.normpath(os.path.join(here, os.path.expanduser(src)))
        for f in fr:
            if left_out(f, excl, root, cwd):
                continue
            if scratch and not os.path.isabs(f) and (
                    at in trees(root) if exe == "git" else on_disk(at, f)):
                continue                # the tree it is in, whole, into /tmp
            if not forbidden_path(src, [f], root, dirs=True, copies=True,
                                  cwd=cwd, there=(lambda _t, e, _d: bool(
                                      git_held([e], root)))
                                  if exe == "git" else None):
                continue
            if exe == "find" and names and not any(
                    fnmatch.fnmatchcase(os.path.basename(f), n)
                    or fnmatch.fnmatchcase(f, n.lstrip("./*") or n)
                    or fnmatch.fnmatchcase("./" + f, n) for n in names) \
                    and not any(glob_reaches(n, files_under(root, f))
                                for n in names):
                continue
            return f
    return ""


SCRATCH_VAR = re.compile(
    r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(?:\"?\$\(\s*mktemp\b([^)]*)\)\"?"
    r"|`\s*mktemp\b([^`]*)`|\"?(/tmp/[^\s;|&<>\"']*)\"?)")


def scratch_vars(cmd: str) -> str:
    """`cmd` with each variable that names a /tmp path put in place.

    preview.14, the first loop on a project-level forbid_read: every
    audit that planted a failure in a copy was denied, five times in
    one experiment, because the copy went to `d=$(mktemp -d
    /tmp/plant.XXXXXX)` and `cp -r . $d/t` has a destination this could
    not see was /tmp. A variable assigned ONCE in the command, to a
    literal /tmp path or to `mktemp` with no directory of its own, is
    read as /tmp; the copy there stays guarded (`forbidden_path(copies=
    True)`), now through the variable too.
    """
    seen = {}
    for m in SCRATCH_VAR.finditer(cmd):
        name, a, b, lit = m.groups()
        args = (a if a is not None else b or "").split()
        ok = bool(lit) or not any(
            w in ("-p", "--tmpdir") or w.startswith(("--tmpdir=", "-p"))
            or (not w.startswith("-") and not w.startswith("/tmp/")
                and "/" in w) for w in args)
        seen.setdefault(name, []).append(lit or ("/tmp/cdd-mktemp" if ok
                                                 else ""))
    for name, vals in seen.items():
        if len(vals) == 1 and vals[0] and len(re.findall(
                rf"(?:^|[\s;&|(]){name}=", cmd)) == 1:
            cmd = re.sub(rf"\$(?:{name}(?![A-Za-z0-9_])|\{{{name}\}})",
                         vals[0], cmd)
    return cmd


# ---- forbid_read in the shell (preview.15) --------------------------------
#
# journal/retro-20261217-twaiocrv2.md, problem 7.2. This held a list of
# READERS (`cat`, `grep`, ...), and no such list is complete: `pdfinfo`,
# `jq`, `mutool`, `ls`, `find` and `chmod` passed, and so did `cat`
# behind `timeout 60`, `bash -c` or a `cd`. The project's goal grew 660
# `forbid_text` strings to cover what this did not. So the rule is the
# other way round: a command that names a forbidden path is denied
# unless it RUNS a program with it, or is one of those that say nothing
# of the content. Still the accidental breach, not the adversarial one
# (module docstring): a script the session writes first is not followed.

NOT_A_READ = {
    "echo", "printf", "test", "[", "[[", ":", "true", "stat", "wc", "du",
    "df", "basename", "dirname", "realpath", "readlink", "sha1sum",
    "sha256sum", "sha512sum", "md5sum", "b2sum", "cksum", "mkdir", "touch",
    "rm", "rmdir", "tee", "export", "unset", "local", "declare",
    "readonly", "kill", "pkill", "pgrep", "source", ".", "trap",
}
RUNNERS = {"pytest", "unittest", "torchrun", "torch", "accelerate",
           "deepspeed", "make", "just", "npm", "yarn", "pnpm", "cargo", "go",
           "tox", "nox", "srun", "sbatch", "mpirun", "streamlit", "uvicorn",
           "gunicorn", "flask"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
INTERPRETER = re.compile(r"^(?:python|pypy|node|deno|bun|ruby|perl|Rscript|"
                         r"julia|java|php|lua)[\d.]*$")
GREPS = {"grep", "rg", "egrep", "fgrep", "zgrep", "rgrep"}
KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!", "{",
            "}"}
WRAPPERS = {"sudo", "env", "nohup", "time", "timeout", "nice", "ionice",
            "stdbuf", "setsid", "xargs", "command", "exec", "taskset"}
RUN_WITH = {"uv", "poetry", "pipenv", "pdm", "hatch", "conda", "mamba"}
WRAPPER_VALUE = {"-n", "-I", "-P", "-L", "-d", "-u", "-g", "-s", "-a", "-E",
                 "-k", "-c", "-p", "-C", "--with", "--python", "--project",
                 "--directory", "--extra", "--group"}
ASSIGNED = re.compile(r"^[A-Za-z_]\w*=")
HEREDOC_OP = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_]\w*)\2")
SUBSTITUTED = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)|`([^`]*)`")
# Inline code that opens a literal path: what `python3 -c "print(open(
# 'data/x').read())"` does is in the call itself.
READ_CALL = re.compile(r"(?:open|read\w*|load\w*|Path|glob|listdir|scandir|"
                       r"walk)\s*\(\s*(?:os\.path\.join\(\s*)?"
                       r"[rbfu]{0,2}(['\"])(.+?)\1")


def cut_heredocs(cmd: str) -> tuple:
    """(the command without its heredoc bodies, the bodies in order). A
    body is data -- prose for a file, or code for an interpreter."""
    lines, out, bodies, i = cmd.split("\n"), [], [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        spans = [q.span() for q in QUOTED.finditer(line)]
        for m in HEREDOC_OP.finditer(line):
            if any(a < m.start() < b for a, b in spans):
                continue
            body = []
            while i < len(lines) and lines[i].strip() != m.group(3):
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("\n".join(body))
    return "\n".join(out), bodies


def peel(words: list) -> list:
    """The command a line of shell finally runs: keywords, assignments
    and wrappers (`timeout 60`, `uv run --frozen`, `xargs -n1`) off."""
    while words:
        exe = os.path.basename(words[0])
        if words[0] in KEYWORDS or ASSIGNED.match(words[0]):
            words = words[1:]
            continue
        if exe in RUN_WITH and words[1:2] == ["run"]:
            words = words[2:]
        elif exe in WRAPPERS:
            words = words[1:]
        else:
            return words
        while words and (words[0].startswith("-") or ASSIGNED.match(words[0])
                         or re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[0])):
            words = words[2 if words[0] in WRAPPER_VALUE else 1:]
    return words


def run_kind(word: str, args: list, root: str, cwd=None) -> tuple:
    """("program", -1): this runs a program, and what it does with a path
    is the program's; ("inline", i): an interpreter handed its code in
    this call, as args[i] (-1: on stdin); ("", -1): a tool that shows,
    opens or moves what it is given."""
    exe = os.path.basename(word)
    if "/" in word:
        tree, p = project_path(word, root, cwd)
        if not re.search(r"(?:^|/)\.?v?env[^/]*/bin/[^/]+$", p) \
                and (tree or is_scratch(p)):
            return "program", -1        # the project's own, or a copy's
    if exe in RUNNERS or re.search(r"\.(?:py|sh|js|ts|rb|pl|R|jl)$", exe):
        return "program", -1            # `uv run x.py`
    if exe not in SHELLS and not INTERPRETER.match(exe):
        return "", -1
    py, i = exe.startswith(("python", "pypy")), 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        if a == "-m" and py:
            top = (args[i + 1:] or [""])[0].split(".")[0]
            here = os.path.join(root, cwd) if cwd not in (None, "?") else root
            return "program" if top in RUNNERS or any(
                os.path.exists(os.path.join(b, s, top + x))
                for b in (root, here) for s in ("", "src")
                for x in ("", ".py") if top) else "", -1
        if re.match(r"^-[A-Za-z]*c$" if py or exe in SHELLS else
                    r"^(?:-\w*[eEpn]|--eval|--print)$", a):
            return "inline", i + 1
        i += 2 if a in ("-W", "-X") else 1
    return "program" if i < len(args) and args[i] != "-" else "inline", -1


def ruler_by_hand(cmd: str, root: str) -> str:
    """The ruler's script, when an exploration is open and this shell
    text runs it. preview.16: the first exploration whose answer did not
    come at once scored its drafts in /tmp, and its record showed one
    try. What was tried is the driver's to know."""
    try:
        with open(os.path.join(root, "pair-state.json")) as fh:
            if not json.load(fh).get("explore"):
                return ""
        with open(os.path.join(root, ".claude", "cdd.json")) as fh:
            words = shlex.split(json.load(fh)["ruler"]["command"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    own = next((project_path(w, root)[1] for w in words
                if os.path.isfile(os.path.join(root, w))), "")
    seen = []
    if own:
        forbid_shell(cmd, [], [], root, seen=seen)
    return own if any(
        run_kind(w, args, root, at)[0] == "program"
        and own in [project_path(x, root, at)[1] for x in [w] + args]
        for w, args, at in seen) else ""


def grep_words(exe: str, args: list) -> tuple:
    """(the files a grep reads, its include globs, its excludes)."""
    files, inc, exc, i, pattern, deep = [], [], [], 0, False, exe in (
        "rg", "rgrep")
    while i < len(args):
        a = args[i].strip("'\"")
        i += 1
        opt, _, val = a.partition("=")
        if opt in ("--include", "--exclude", "--exclude-dir", "--glob", "-g"):
            if not val and i < len(args):
                val, i = args[i].strip("'\""), i + 1
            (exc if opt.startswith("--ex") or val.startswith("!")
             else inc).append(val.lstrip("!"))
        elif opt in ("--regexp", "-e") or re.match(r"^-[a-zA-Z]+e$", a):
            pattern, i = True, i + (0 if val else 1)
        elif opt in ("-f", "--file"):
            pattern = True              # the next word is a file it reads
            files += [val] if val else []
        elif a in ("-m", "-A", "-B", "-C", "-d", "-t", "-T", "-j", "-M"):
            i += 1
        elif a.startswith("-") and a != "-":
            deep = deep or a in ("--recursive", "--dereference-recursive") \
                or bool(re.match(r"^-[a-zA-Z]*[rR]", a))
        elif not pattern:
            pattern = True
        else:
            files.append(a)
    return files or (["."] if deep and exe != "rg" else []), inc, exc


def forbid_shell(cmd: str, fr: list, user_fr: list, root: str,
                 cwd=None, env=None, depth: int = 0, seen=None) -> str:
    """Why this shell text reads what forbid_read names, or "". Each
    command is decided where it stands: the directory a `cd` left it in,
    the assignments before it, the wrappers in front of it. `seen`
    collects them: (word, args, directory)."""
    if depth > 4:
        return ""
    env = dict(env or {})
    cmd, bodies = cut_heredocs(cmd.replace("\\\n", " "))
    cmd = re.sub(r"(?m)^[ \t]*#[^\n]*$", "", cmd)   # an apostrophe in one
    # `:(exclude)x` is `:!x` (its parentheses would split the segment)
    cmd = strip_comments(scratch_vars(cmd.replace(":(exclude)", ":!")))
    spans = []

    def hide(m):
        spans.append(m.group(0))
        return f"\x01{len(spans) - 1}\x02"

    def show(w):
        return re.sub("\x01(\\d+)\x02", lambda m: spans[int(m.group(1))], w)

    def plain(w):
        return expand(re.sub(r"['\"]", "", w), env)
    # `\(` of a find is a word, not a subshell
    masked = re.sub(r"\\[();|&<>]", hide, QUOTED.sub(hide, cmd))
    masked = re.sub(r"\d*>&(?:\d+|-)", " ", masked)
    pieces = re.split(r"(\|\||&&|\$\(|[|;&\n()`])",
                      re.sub(r"&>>?", " >", masked))
    scopes = []

    def again(text, watch=seen):
        return forbid_shell(text, fr, user_fr, root, cwd, env, depth + 1,
                            watch)

    def named(words, dirs=False, entries=None, there=None, skip=(),
              at=None):
        for w in map(plain, words):
            if re.match(r"^(?!file:)[a-z][\w+.-]*://", w):
                continue                # a URL, not a path
            if w.startswith("-") and "=" not in w:
                continue
            for c in dict.fromkeys((w, w.split("=", 1)[-1])):
                hit = forbidden_path(
                    c.replace("file://", "").lstrip("@"),
                    # a word with a space is a path only as written: an
                    # awk program is not what `*private*` names
                    [f for f in (fr if entries is None else entries)
                     if f not in skip and not (
                         WILD.search(f) and re.search(r"\s", c))],
                    root, dirs=dirs, copies=True,
                    cwd=at or cwd, there=there)
                if hit:
                    return hit
        return ""

    def no(hit, how, hint="Only a program may be run on it (`python3 "
                          "<script> ...`, the project's own)"):
        return (f"The project forbids reading `{hit}` (forbid_read; {how}). "
                f"{hint}") if hit else ""

    def decide(words, fed, body):
        word, args = plain(words[0]), words[1:]
        exe = os.path.basename(word)
        if seen is not None:
            seen.append((word, [plain(a) for a in args], cwd))
        if "$" in word:
            return ""                   # unresolved: fails OPEN
        if "--" in args and any(os.path.basename(plain(a)) == "loop.py"
                                for a in [word] + args[:args.index("--")]):
            tail = args[args.index("--") + 1:]      # `loop.py pair run --`
            return again(tail[0][1:-1] if len(tail) == 1
                         and tail[0][:1] in "'\"" else " ".join(tail),
                         watch=None)    # the driver runs it, not the session
        if exe == "eval":
            return again(" ".join(map(plain, args)))
        kind, at = run_kind(word, list(map(plain, args)), root, cwd)
        if kind == "inline":
            code = args[at] if 0 <= at < len(args) else ""
            rest = [a for i, a in enumerate(args) if i != at]
            code = re.sub(r"\\([\"$`\\])", r"\1", code[1:-1]) \
                if code[:1] == '"' else code.strip("'")
            code += "\n" + (body or "")
            if exe in SHELLS:
                return again(code)
            hit = next((h for _q, p in READ_CALL.findall(code)
                        if (h := named([p]))), "")
            return no(hit or named(rest + fed), f"the code `{exe}` is given "
                                                f"in this call opens it")
        hit = copy_reach(exe, [plain(a) for a in args], fr, user_fr, root,
                         cwd)                               # preview.7
        if hit:
            return no(hit, f"`{exe}` copies or packs a directory holding "
                           f"it", "Leave out what is forbidden (`rsync -a "
                      + " ".join(f"--exclude={f}" for f in fr)
                      + f" . /tmp/x`, `tar --exclude`, `zip -x`, `:!{hit}`),"
                        f" or copy the whole project into /tmp")
        if exe == "git":
            rest, at = [plain(a) for a in args], cwd
            while rest and rest[0].startswith("-"):      # `git -C <dir>`
                two = rest[0] in ("-C", "-c", "--git-dir", "--work-tree")
                if rest[0] == "-C" and rest[1:]:
                    at = os.path.join(cwd if cwd and cwd != "?" else root,
                                      rest[1])
                rest = rest[2 if two else 1:]
            sub, rest = (rest[0], rest[1:]) if rest else ("", [])
            if sub == "add":                               # preview.16
                return no(named([w for w in rest if not EXCLUDED.match(w)],
                                entries=user_fr, at=at),
                          "`git add` puts it into the repository")
            if sub not in GIT_READERS:
                return ""
            # A summary is not a read (the T2' audit checked the harness
            # was untouched with `git diff --stat -- bench`); `git log`
            # shows content only with a patch flag. preview.14:
            # `--stat=200` is `--stat` (journal/retro-20261210.md 9.1).
            if {w.split("=", 1)[0] for w in rest} & GIT_SUMMARY or (
                    sub == "log" and not any(
                        w in ("-p", "--patch") or w.startswith("-L")
                        for w in rest)):
                return ""
            out = [m.group(1) for w in rest if (m := EXCLUDED.match(w))]
            files = [w for w in rest if not EXCLUDED.match(w)]
            if sub == "grep":
                files = grep_words("git", files)[0]
            held = [f for f in user_fr if not left_out(f, out, root, at)]
            # `<rev>:<path>` is from the top of the repository
            hit = named(files, entries=held, at=at) or named(
                [w.split(":", 1)[1] for w in files if ":" in w],
                entries=held, at=root) or git_held(
                [f for f in held if named(files, dirs=True, entries=[f],
                                          there=lambda *_: True, at=at)],
                root)
            return no(hit, "`git`", "A summary (--stat, --name-only, "
                      "--quiet) is not a read, and `:!<path>` leaves it out")
        if exe in NOT_A_READ or kind == "program":
            return ""
        if exe in GREPS:
            files, inc, exc = grep_words(exe, [plain(a) for a in args])
            skip = [f for f in fr if left_out(f, exc, root, cwd) or (
                inc and not glob_reaches(",".join(inc),
                                         [f] + files_under(root, f)))]
            return no(named(files + fed, dirs=True, skip=skip), f"`{exe}`",
                      "`--exclude-dir=` and `--include=` leave it out")
        if exe in ("ls", "find", "tree"):
            itself = exe == "ls" and any(re.match(r"^-[A-Za-z]*d", a)
                                         for a in args)
            if exe == "find":           # its start points, not its tests
                while args and args[0] in ("-L", "-H", "-P"):
                    args = args[1:]
                args = args[:next((i for i, a in enumerate(args)
                                   if re.match(r"^[-(!\\]", a)), len(args))]
            for a in args:
                hit = named([a])
                if hit and not is_file(hit, root) and not (
                        itself and project_path(plain(a), root, cwd)[1]
                        == hit):
                    return no(hit, f"`{exe}` lists what is in it",
                              "`ls -d` shows that it is there")
            return ""
        said = [plain(a) for a in args]
        if exe in ("rsync", "zip") or (exe == "tar" and tar_packs(said)) \
                or (exe == "7z" and said[:1] in (["a"], ["u"])) \
                or (exe == "cp" and any(re.match(
                    r"^-[A-Za-z]*[rRa]|^--(?:recursive|archive)$", x)
                    for x in said)):
            return ""                   # copy_reach() decided
        if exe == "cp" and not cp_into(said):
            args = args[:-1]            # the last word is written, not read
        if exe in ("tar", "unzip"):     # nor is where it unpacks to
            args = [a for i, a in enumerate(args)
                    if not plain(a).startswith("--directory=")
                    and not (i and re.match(r"^(-[A-Za-z]*C|--directory|-d)$",
                                            args[i - 1]))]
        deep = any(re.match(r"^-[A-Za-z]*[rR]|^--recursive$", plain(a))
                   for a in args) or exe in ("tar", "unzip")
        return no(named(args + fed, dirs=deep), f"`{exe}` names it")

    for i in range(0, len(pieces), 2):
        sep = pieces[i - 1] if i else ""
        if sep in ("(", "$("):
            scopes.append((cwd, dict(env)))
        elif sep == ")" and scopes:
            cwd, env = scopes.pop()
        words, fed, body, raw = [], [], None, [
            show(w) for w in pieces[i].split()]
        for s in re.findall("\x01(\\d+)\x02", pieces[i]):
            if spans[int(s)][0] == '"':       # "$(cat data/x)" runs too
                for a, b in SUBSTITUTED.findall(spans[int(s)]):
                    why = again(a or b)
                    if why:
                        return why
        while raw:                      # redirections off the words
            m = re.match(r"^\d*(<<<|<<-?|<|>>|>\||>)(.*)$", raw[0], re.S)
            w = raw.pop(0)
            if not m:
                words.append(w)
                continue
            val = m.group(2) or (raw.pop(0) if raw else "")
            if m.group(1).startswith("<<") and m.group(1) != "<<<":
                body = (body or "") + (bodies.pop(0) if bodies else "")
            elif m.group(1) == "<":
                fed.append(val)
        for w in words:
            if ASSIGNED.match(w):
                env[w.split("=", 1)[0]] = plain(w.split("=", 1)[1])
        if words[:1] == ["for"] and "in" in words:
            vals = words[words.index("in") + 1:]
            env[words[1]] = plain(next((v for v in vals if named([v])),
                                       vals[0] if vals else ""))
            continue                    # what the loop does with it decides
        words = peel(words)
        if words and plain(words[0]) in ("cd", "pushd"):
            cwd = follow_cd(list(map(plain, words)), env, cwd, root)
            why = no("" if cwd == "?" else named([cwd]), "`cd` into it")
        else:
            why = decide(words, fed, body) if words else no(named(fed), "`<`")
        if why:
            return why
    return ""


def is_file(entry: str, root: str) -> bool:
    return any(os.path.isfile(os.path.join(t, entry)) for t in trees(root))


# What the loop's sessions write for each other to read: it is never run,
# and it names a forbidden thing in order to keep it (preview.16: seven of
# one toy's eight refusals were a contract, a plan, a declaration and four
# audits saying which path they had left alone).
PAPERS = ("Evaluation.md", "verdict.json", "Experiment.md", "strategy.json",
          "Plan.md", "Triage.md")
_PAPER = (r">>?\s*['\"]?(?:[^\s'\"<>|;&]*/)?(?:"
          + "|".join(map(re.escape, PAPERS)) + r")['\"]?")
_DOC = r"<<-?\s*['\"]?\w+['\"]?"
TO_PAPER = re.compile(rf"(?:^|[;&(])\s*cat\s*(?:{_PAPER}\s*{_DOC}|"
                      rf"{_DOC}\s*{_PAPER})\s*(?:[;&)][^|]*)?$")


def without_papers(cmd: str) -> str:
    """The shell text less the heredoc bodies a plain `cat` writes into
    PAPERS. What may run stays in: a body another command reads, one the
    shell expands (`$(...)` under an unquoted word), a line that pipes."""
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        docs = list(HEREDOC_OP.finditer(line))
        for m in docs:
            body = []
            while i < len(lines) and lines[i].strip() != m.group(3):
                body.append(lines[i])
                i += 1
            if len(docs) > 1 or not TO_PAPER.search(line) or (
                    not m.group(2) and SUBSTITUTED.search("\n".join(body))):
                out += body
    return "\n".join(out)


def forbid_problem(name: str, args, root: str, record: bool = False,
                   traces: bool = True) -> str:
    """Why the user forbids this call, or "" (8.4.0-preview.2).

    The user's constraints bind every session, and with nobody between
    the goal and its end, a constraint stated only in prose was broken
    three times in one toy goal (a Generator printed a source the Goal
    forbade; two audits ran `cat bench/*.py`). This is the mechanical
    part: `forbid_text` denies any call whose input contains the string
    (a host, a dataset path, `curl`); `forbid_read` denies READING a
    path -- a tool that reads or lists it, a command that names it
    (forbid_shell) -- while running a program on it stays allowed. Best
    effort like everything here. Real confinement is the VM.

    `record`: the call writes one of PAPERS, so `forbid_text` does not
    apply to it (preview.6: an Evaluator's record quoted the `git clone`
    the hook had denied it, and the record was denied too).
    """
    fr, ft = goal_forbid(root)
    if not fr and not ft:
        return ""
    texts = strings_in(args)
    said = texts
    if (name == "Bash" or name in SHELL_TOOLS) and isinstance(args, dict):
        said = [without_papers(x) for x in texts]
    for t in ([] if record else ft):
        if any(t in x for x in said):
            return f"The project forbids `{t}` (forbid_text)"
    if not fr:
        return ""
    user_fr = fr
    # preview.3: the session transcripts hold whatever an earlier session
    # read -- the toy's panel found the forbidden source in one. (Git
    # cannot show them: they are gitignored.)
    # preview.14: not for the user's own session -- a `[retro]` reads them.
    fr = fr + (["journal/traces"] if traces else [])
    if name in ("Grep", "grep_search") and isinstance(args, dict):
        # preview.3: a search reads a forbidden file only when the file is
        # under where it looks (no path: the whole tree) AND its glob
        # matches it. The panel's members were denied for
        # Grep(glob="**/Goal.md") with no path, and for a `.claude/`
        # search filtered to *.md because a forbidden .sh sat under it.
        where = search_paths(args)
        g = args.get("glob") or args.get("Includes") or ""
        g = ",".join(map(str, g)) if isinstance(g, list) else str(g).strip()
        for f in fr:
            if not any(forbidden_path(w, [f], root, dirs=True, copies=True)
                       for w in where or ["."]):
                continue
            if g and not glob_reaches(g, [f] + files_under(root, f)):
                continue
            if not where:
                return (f"The project forbids reading `{f}` (forbid_read), and a "
                        f"search with no path reads the whole tree: give a "
                        f"path or a glob that leaves it out")
            return f"The project forbids reading `{f}` (forbid_read)"
        return ""
    if name in CONTENT_READ_TOOLS or name in LISTING_TOOLS:
        lists = name in LISTING_TOOLS
        if lists and isinstance(args, dict) and args.get("path") \
                and args.get("pattern"):
            texts = texts + [os.path.join(str(args["path"]),
                                          str(args["pattern"]))]
        for x in texts:
            hit = forbidden_path(x, fr, root, dirs=not lists, copies=True)
            if hit and not (lists and is_file(hit, root)):
                return f"The project forbids reading `{hit}` (forbid_read)"
        return ""
    if (name == "Bash" or name in SHELL_TOOLS) and isinstance(args, dict):
        key, at = SHELL_TOOLS.get(name, ("command", ""))
        return forbid_shell(str(args.get(key) or ""), fr, user_fr, root,
                            cwd=str(args.get(at) or "") or None)
    return ""


def as_claude_call(call):
    """(tool_name, tool_input) in Claude's terms, from any caller's
    payload; ("", {}) for a read-only tool; (None, name) for a tool the
    hook does not know."""
    if VIA == "agy" and isinstance(call, dict) and "toolCall" in call:
        tc = call.get("toolCall") or {}
        name, args = tc.get("name", ""), tc.get("args") or {}
        root = (call.get("workspacePaths") or [None])[0] or call.get("cwd")
        if isinstance(root, str) and root:
            os.environ["CLAUDE_PROJECT_DIR"] = root
    else:
        name, args = call.get("tool_name", ""), call.get("tool_input")
    if not isinstance(args, dict):
        return name, args               # malformed: main() denies it
    if name in SHELL_TOOLS:
        key, cwd_key = SHELL_TOOLS[name]
        cmd, cwd = args.get(key, ""), args.get(cwd_key) or ""
        if isinstance(cwd, str) and cwd and isinstance(cmd, str):
            cmd = f"cd {shlex.quote(cwd)} && {cmd}"   # follow_cd() reads it
        return "Bash", {"command": cmd}
    if name in WRITE_TOOLS:
        path = next((args[k] for k in PATH_KEYS if k in args), None)
        if path is None:
            return None, name
        return WRITE_TOOLS[name], {"file_path": path}
    if name in CLAUDE_TOOLS or VIA == "":
        return name, args
    if name in READ_ONLY:
        return "", {}
    return None, name


# Files no agent session may ever write (user- or driver-owned).
PROTECTED_ALWAYS = (
    "goal.md", "goal.json", "ledger.jsonl", "loop-state.json",
    "events.jsonl",
    # 8.4.0-preview: the driver applies the Evaluator's draft to
    # Findings.md; no session edits it. goal-state.json is the outer
    # driver's state.
    "findings.md", "goal-state.json",
    "pair-state.json",          # preview.10: the driver opens and closes it
    "next.jsonl",               # preview.12: the owner's queue
)

# 8.4.0-preview: the experiment contract. Only the Strategist writes it,
# before the review freezes it; every other role reads it.
STRATEGIST_FILES = ("experiment.md", "strategy.json")
KNOWN_ROLES = ("strategist", "planner", "generator", "evaluator",
               "pair")                                     # preview.10

# Git subcommands that mutate state (only the driver commits).
#
# The gap between `git` and its subcommand excludes every shell
# separator, NEWLINE INCLUDED. Without \n\r the net spans lines: a
# read-only `git log` on one line and a bare `add` on any later line of
# the same multi-line Bash batch matched as one command. That is the
# false-positive class loop-protocol.md section 3 calls a defect rather
# than caution, and it cost loop 6 an escalation at ticket 1 -- nine
# denials, and an Evaluator audit killed before it ran the test suite.
# Verified after the fix: `git commit -m x`, `git add -A`,
# `git  checkout main` and `cd /tmp && git push` are all still denied.
#
# v8.1.18: `(?!-)` after the subcommand. `\bmerge\b` matched the
# `merge` of `git merge-base`, a read-only query, and killed the FINAL
# Evaluator audit in three deployments -- each patched it locally,
# none sent the patch home (journal/retro-20261015-cross-project.md,
# A2a: EBFT M3, NVFP4 L9, DF 10-10). A hyphen continues the subcommand
# name; it is never a gap before an argument.
#
# 8.2.3: `(?<=\s)` before it. A subcommand is a word of its own; `\b`
# also matched inside an option or a path, so `git clone --no-checkout
# <repo> /tmp/x` was denied as `checkout`, and `git log -- docs/merge.md`
# as `merge` (journal/from-taujudgeexp-retro-20261110.md, problem 4).
GIT_WRITE = re.compile(
    r"\bgit\b[^|;&\n\r]*(?<=\s)(commit|add|reset|checkout|push|tag|merge|"
    r"rebase|stash|rm|mv|restore|switch|cherry-pick|revert|clean|worktree)"
    r"\b(?!-)"
)
# `git -C <tree>`: the repository a git command acts on, when it is not
# the working directory (v8.1.18, see git_write_denied()).
GIT_C = re.compile(r"\bgit\s+(?:-\S+\s+)*?-C\s*(\S+)")

# Read-only invocations whose SUBCOMMAND shares a name with a write.
# Scrubbed out of the command before GIT_WRITE sees it. Each form here
# must end at a shell separator or end-of-string, so an argument that
# turns the listing into a mutation (`git tag v1.0`) does not match and
# stays subject to the net above. `git stash` bare is a WRITE and is
# deliberately absent -- only its `list`/`show` forms are read-only.
# 8.2.3: `git -C <dir>` may stand between `git` and the listing form.
# `git -C <primary> worktree list` -- how a session in a worktree finds
# the primary tree -- was denied five times in one deployment (same
# retro) while the bare form was allowed.
GIT_READONLY = re.compile(
    r"\bgit\s+(?:-C\s*\S+\s+)*(?:"
    r"tag(?:\s+(?:-n\d*|--sort\s*=\s*\S+"
    r"|(?:-l|--list)(?:\s+(?:'[^']*'|\"[^\"]*\"|[^-\s|;&][^\s|;&]*))?))*"
    # v8.1.16: the listing forms take OPTIONS. `git worktree list
    # --porcelain` and `git stash show -p` failed the end-of-segment
    # lookahead and fell through to GIT_WRITE -- the agentRl train-v1
    # loop was denied `git worktree list` as a git write
    # (journal/from-agentrl-retro-20260902.md, problem 1). An argument
    # cannot turn either listing into a mutation, so any run of
    # non-separator tokens is admitted after them.
    r"|stash\s+(?:list|show)(?:\s+[^\s|;&]+)*"
    r"|worktree\s+list(?:\s+-[-\w]+)*"
    # 8.2.4: `git clean -n` / `--dry-run` removes nothing. The first
    # toy run of 8.2.3 denied an Evaluator's `git clean -ndx` -- its
    # listing of what a ticket left untracked. A dry-run flag anywhere
    # among the options makes the whole invocation a listing.
    r"|clean(?=(?:\s+-[-\w]+)*\s+(?:-[a-zA-Z]*n[a-zA-Z]*|--dry-run)\b)"
    r"(?:\s+[^\s|;&]+)*"
    r")"
    # A trailing redirect does not turn a listing into a write. Without
    # this, `git worktree list 2>&1` -- the Evaluator's standard
    # orientation command -- failed the end-of-segment lookahead and
    # fell through to GIT_WRITE. Any file the redirect names is still
    # decided separately by bash_write_targets().
    r"(?:\s*(?:\d*>>?\s*[^\s|;&]+|\d*>&\d+))*"
    r"\s*(?=$|[|;&\n\r])"
)

# 8.2.3: the enforcement machinery itself. Neither the matrix nor this
# hook named `.claude/` or `.git/`, so a Planner -- and a Generator with
# an empty Boundary -- could rewrite this file, settings.json, the
# driver, or a git hook the driver's next commit runs. A path list, not
# a pattern.
MACHINERY_DIRS = (".claude/", ".git/")

# Core files by lowercase basename or path fragment.
CORE_FILES = (
    "concept.md", "architecture.md", "readme.md", "plan.md",
    "triage.md", "claude.md",
)
CORE_DIRS = ("skills/", "docs/")


def resolve(path: str) -> tuple:
    """(project root, absolute target) with symlinks RESOLVED, both.

    v8.1.11. Both sides used `abspath`, which normalises `..` but
    follows nothing, so the hook decided the token it was handed rather
    than the file that would actually be written. The Evaluator that
    reviewed the /tmp carve-out on 2026-08-11 filed this itself
    (non-blocking F3): `/tmp/x -> <repo>/goal.json` reads as scratch and
    is permitted, because only the unresolved prefix was ever compared.

    The root is resolved too, and that is not decoration: resolving one
    side only would make `relpath` return `../..` for every project
    living under a symlinked path (`/home/me -> /mnt/home/me`), and a
    target that resolves outside the repo is SKIPPED on the Bash branch.
    A half-resolved pair fails OPEN across the whole matrix -- strictly
    worse than the abspath it replaces.
    """
    root = os.path.realpath(
        os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd()))
    return root, os.path.realpath(
        path if os.path.isabs(path) else os.path.join(root, path))


def norm(path: str) -> str:
    root, p = resolve(path)
    rel = os.path.relpath(p, root)
    return rel.replace("\\", "/").lower()


def is_scratch(path: str) -> bool:
    """True for /tmp scratch -- outside the repo, outside the matrix.

    v8.1.9c. The Bash branch already skips any target resolving outside
    the repo ("outside the repo: VM's problem, not ours"), so
    `echo x > /tmp/f` was permitted for every role -- while the
    Write/Edit branch had no such exemption, so the SAME action was
    denied through the tool and allowed through the shell. A rule that
    depends on which tool you reach for is not a rule.

    That inconsistency stopped a provenance audit mid-flight on
    2026-08-11: `.claude/agents/cdd-evaluator.md` REQUIRES
    reconstructing prior states in /tmp to verify claims, and the hook
    denied `Write: /tmp/evaluator_independent_check.py` on the very
    iteration where five criteria first went green -- so the audit that
    earns a green could not be performed, and the Evaluator correctly
    escalated rather than working around it. Denying the auditor its
    scratch space defeats loop-protocol.md section 7.

    Deliberately scoped to /tmp: a ticket Boundary reaching outside the
    repo (the lmms-eval clone) is still enforced exactly as before, so
    a Generator can still write only the clone files its ticket names.

    v8.1.11: decided on the RESOLVED path (see resolve()), so a /tmp
    symlink pointing back into the repo is not scratch -- and a project
    that itself lives under /tmp is not one big carve-out. Scratch means
    outside the repo, which is a two-sided test; the one-sided prefix
    check disabled the entire matrix for any tree rooted in /tmp (a CI
    checkout, `toy_project.sh /tmp/...`), and it disabled it silently.
    """
    root, p = resolve(path)
    if any(p == t or p.startswith(t + os.sep) for t in trees(root)):
        return False                  # inside the project: not scratch
    tmp = os.path.realpath("/tmp")
    return p == tmp or p.startswith(tmp + os.sep)


def is_protected_always(rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1]
    return base in PROTECTED_ALWAYS


def is_machinery(rel: str) -> bool:
    return any(rel.startswith(d) or rel == d.rstrip("/")
               for d in MACHINERY_DIRS)


def is_core(rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1]
    return base in CORE_FILES or any(rel.startswith(d) for d in CORE_DIRS)


def hard_write(rel: str) -> bool:
    """A shell write that is denied, not logged (8.4.0-preview): the files
    the loop's contract and memory live in, and the machinery."""
    return (is_protected_always(rel) or is_machinery(rel) or is_core(rel)
            or rel == "design.md"               # preview.9: the owner's
            or rel.startswith("journal/")       # the driver's record
            or rel.rsplit("/", 1)[-1] in STRATEGIST_FILES)


def log_only(msg: str, rel: str) -> None:
    """Record a shell write the matrix would refuse, and allow it
    (8.4.0-preview). Same record shape as denials.log, its own file, so
    the driver's denial count stays a count of denials. One stderr line
    says so (an allow's stderr is not shown to the agent)."""
    print(f"CDD authority: LOGGED, allowed. {msg}", file=sys.stderr)
    try:
        root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
        if not os.path.isdir(root):
            return
        d = os.path.join(root, "logs")
        os.makedirs(d, exist_ok=True)
        tz = clock_tz()
        stamp = (datetime.datetime.now(tz) if tz else
                 datetime.datetime.now().astimezone()
                 ).isoformat(timespec="seconds")
        summary = CALL_SUMMARY[:300].replace("\n", "\\n")
        with open(os.path.join(d, "bash-writes.log"), "a") as fh:
            fh.write(f"{stamp}\t{os.environ.get('CDD_ROLE', '-')}\t{msg}"
                     f"\t{summary}\ttoken={rel}\n")
    except Exception:
        pass


def in_boundary(rel: str, boundary: list[str]) -> bool:
    if rel.startswith("logs/"):
        return True
    # v8.1.18: a Boundary entry written with a trailing slash covers the
    # directory ITSELF, not only what is under it. `rel == b` compared
    # `runs/x` against `runs/x/`, so `rm -rf runs/x` was denied for a
    # ticket whose Boundary named `runs/x/` -- a Generator stop and a
    # replan, after which every later plan had to remember "no trailing
    # slash" as folklore (journal/retro-20261015-cross-project.md, A1:
    # EBFT M5b).
    #
    # 8.2.3: an entry is a file or a directory, never a string prefix.
    # A third clause, `rel.startswith(b)`, let Boundary `src` admit
    # `src2/evil.py`. The driver's covers() had the same clause and
    # loses it in the same release, so the plan gate and the hook agree.
    return any(rel == b.rstrip("/") or rel.startswith(b.rstrip("/") + "/")
               for b in boundary)


# Write targets a shell command would create/modify. Over-approximates
# (a quoted ">" may be misread) — over-denial is the safe direction, and
# the Generator is told to STOP and report rather than improvise.
SEGMENT = re.compile(r"[|;&\n]+")
# `(?:\d|(?<![-\d]))>` — a redirect is either `N>` or a `>` NOT preceded
# by `-`. v8.1.7: without the lookbehind, the `>` of a Python return
# annotation read as a redirect, so `def f(x: str) -> int:` denied the
# command and named `int:` as the write target. That is the pattern
# failing CLOSED on legal work — strictly worse than the documented
# heredoc blind spot, which only fails open — and it is what pushed the
# 2026-07-31 Evaluator into stripping annotations from its repro copies
# instead of stopping (journal/retro-20260731-toy-816.md, problem 3).
# v8.1.9b: `(?!=)` — `>=` is a comparison, not a redirect. The sibling
# of the v8.1.7 `->` fix one line up: a read-only Evaluator heredoc
# doing `if s['reward'] >= 1` was denied as a shell write to '=1'
# (2026-08-03, second false-positive escalation in one loop).
REDIRECT = re.compile(r"(?:\d|(?<![-\d]))>>?(?!=)\s*([^\s|;&<>]+)")
# A heredoc body is DATA, not shell. The module docstring has always
# declared heredocs out of scope (fail OPEN); scanning their lines as
# segments made them fail CLOSED instead — the code contradicting its
# own contract. Truncate at the first heredoc operator; anything after
# the terminator is forfeited to the documented blind spot.
HEREDOC = re.compile(r"<<-?\s*['\"]?\w")
# A quoted span is LITERAL in shell — a `>` inside one is never a
# redirect. v8.1.9b third false positive in one loop (2026-08-03):
# `git show --format='%an <%ae>%n...'` denied a read-only Evaluator as
# a shell write to '%n%ad%n%s%n'. Quoted spans containing shell
# metacharacters are blanked before the scan (they cannot be operators);
# spans WITHOUT metacharacters stay, so a quoted write target
# (`tee 'Plan.md'`) is still caught.
#
# v8.1.16: a backslash-escaped quote does not END a double-quoted span.
# `python3 -c "print(f\"{x:>5}\")"` paired the first `"` with the
# escaped one, so the span closed early and the `>` of the format spec
# leaked out as a redirect to `5}` (journal/from-aibench-retro-20260902.md,
# problem 2b). The shell's own rule is the one applied: inside double
# quotes `\"` is a character, and a single-quoted span has no escapes.
QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
# v8.1.18: a NEWLINE inside a quoted span makes it data too. The target
# scan splits segments on `\n` AFTER blanking the risky quoted spans, so
# GNU sed's multi-line append -- `sed -i '1a\` NEWLINE `text' file` --
# was cut at the newline and its first line `'1a\` became the trailing
# argument, decided as a write to `1a/` outside the Boundary
# (journal/retro-20261015-cross-project.md, A4: JEV loop 6). A span that
# spans lines cannot be a path.
_META = re.compile(r"[|;&<>\n]")
# 8.2.1: a shell COMMENT is data on every net. The first live run of
# 8.2.1 denied a read-only Evaluator's `cp -r src tests scripts
# /tmp/eval_sandbox/   # restore clean copy` as a write to 'copy' -- the
# trailing-argument rule read the last word of the comment as cp's
# destination. A `#` opens a comment only at the start of a word and
# outside quotes, so quoted spans are masked (same length) before the
# comment positions are found, and the original text is cut there.
_COMMENT = re.compile(r"(?:^|(?<=\s))#[^\n]*")


def strip_comments(cmd: str) -> str:
    masked = QUOTED.sub(lambda q: "x" * len(q.group(0)), cmd)
    out, i = [], 0
    for m in _COMMENT.finditer(masked):
        out.append(cmd[i:m.start()])
        i = m.end()
    out.append(cmd[i:])
    return "".join(out)


LAST_ARG_CMDS = re.compile(r"^\s*(?:sudo\s+)?(sed|install|truncate)\b")
ALL_ARG_CMDS = re.compile(r"^\s*(?:sudo\s+)?(rm|tee|shred)\b")
DD_OF = re.compile(r"\bdd\b[^|;&]*?\bof=([^\s|;&]+)")
# A token that IS redirect syntax (`>`, `>>`, `2>`, `2>&1`, `<`). The
# ALL_ARG_CMDS token scan stops here: redirect TARGETS are REDIRECT's
# job, decided by target one line up. v8.1.9b: `tee logs/latest.log
# > /dev/null` handed the bare `>` token to the role decision as a
# write target named '>', which denied a read-only Evaluator running a
# ticket's mandated Run Command (2026-08-03) — the same
# false-positive-by-syntax class as the `2>&1` co-occurrence denial
# fixed in v8.1.9 (loop-protocol.md #3: denying a command that merely
# NAMES a protected file is a defect, not caution).
REDIR_TOK = re.compile(r"^\d*>>?|^<")
# A redirect operator with NO target glued to it (`>`, `>>`, `2>`, `<`):
# its target is the NEXT token, which must be dropped too. `2>/dev/null`
# carries its own and consumes nothing further.
BARE_REDIR = re.compile(r"\d*>>?|<")
# Literal shell assignments, resolved INCREMENTALLY as the segments are
# walked. v8.1.13: the scan handed `$M` to the role decision, which read
# it as a repo-relative file named `$m` and denied the Evaluator's
# contractual /tmp reconstruction (`M=/tmp/eval-check; cp -r src "$M/"`,
# 2026-08-19 03:55). That denial is what pushed a control tower into
# patching this hook under a running loop, where its patch opened a
# fail-open (journal/from-aibench-loop10-postmortem.md).
#
# POSITION IS THE WHOLE POINT, and is exactly what that patch got wrong:
# it collected assignments with `finditer`, last-write-wins, so
# `M=Architecture.md; echo x > $M; M=/tmp/ok` resolved the redirect
# against an assignment that runs AFTER it, and ALLOWED a write to a
# core file. Each segment is resolved against the assignments that
# PRECEDE it, which is what the shell does; an assignment inside a
# segment binds the command that segment prefixes (`M=/tmp/x cp a "$M"`).
#
# A target still containing `$` after resolution is DROPPED, not guessed
# at. Expansion is out of scope per the module docstring, and that
# contract says fail OPEN; `$(...)` and unset names land here. The loose
# co-occurrence net in main() is what still guards the goal/ledger/state
# files when a name reaches them by a road this cannot follow.
ASSIGN = re.compile(r"(?:^|\s)([A-Za-z_]\w*)=([^\s;|&<>]*)")
VAR = re.compile(r"\$\{(\w+)\}|\$(\w+)")


def expand(tok: str, env: dict) -> str:
    """Substitute the literal assignments seen so far. An unknown name
    is left as it is, so the caller can drop it."""
    return VAR.sub(
        lambda m: env.get(m.group(1) or m.group(2), m.group(0)), tok)


def follow_cd(words: list, env: dict, cwd, root: str):
    """The working directory after a `cd`/`pushd` segment: an absolute
    path, a path joined onto the tracked one, or "?" when the hook
    cannot follow (no argument, `-`, `~`, an unresolved `$`). Shared by
    the target scan (v8.1.16) and the git net (v8.1.18)."""
    args = [w for w in words[1:] if not w.startswith("-")]
    arg = expand(args[0], env).strip("'\"") if args else ""
    if not arg or arg.startswith("~") or "$" in arg:
        return "?"
    if os.path.isabs(arg):
        return arg
    if cwd != "?":
        return os.path.join(cwd or root, arg)
    return cwd


PIECES = re.compile(r"[|;&\n]+|([()])")


def shell_pieces(cmd: str) -> list:
    """The command's segments, with every `(` and `)` a piece of its own.

    8.2.5: splitting on `|;&` alone left `(cd X` as a `cd` segment of
    the OUTER shell, so a subshell's `cd` leaked into every later
    segment -- both ways. `cd /tmp/x && (cd <repo> && git show) >
    out.txt` denied an Evaluator's scratch write and cost a bought audit
    (journal/from-ifw-retro-20261201.md problem 7), while `(cd /tmp);
    echo x > Architecture.md` and `(cd /tmp); git commit` were ALLOWED.
    Callers save the scope (cwd, assignments) at `(` -- `$(` included --
    and restore it at `)`, so a redirect after `)` resolves where the
    outer shell runs. A paren inside a quoted span is data; an unmatched
    `)` (a `case` pattern) restores nothing.
    """
    cmd = QUOTED.sub(lambda q: re.sub(r"[()]", " ", q.group(0)), cmd)
    return [p for p in PIECES.split(cmd) if p]


COPY_CMDS = re.compile(r"^\s*(?:sudo\s+)?(cp|mv)\b")


def copy_targets(toks: list, env: dict, cwd, root: str) -> list:
    """What one `cp` / `mv` segment writes.

    8.2.3. The trailing argument was the only target, and `cp` sat in
    the loose co-occurrence net: so `cp goal.json /tmp/x/` -- a read of
    a protected file -- was denied (four times in one deployment,
    journal/from-taujudgeexp-retro-20261110.md, problem 4), while `mv
    Plan.md src/x.md` was allowed although it removes a core file. Now:
    a copy INTO a directory writes `<dir>/<basename>` for each source,
    `-t <dir>` is read, and `mv` writes its sources too. `cp`'s sources
    are reads.
    """
    start = 2 if toks[0] == "sudo" else 1
    verb = toks[start - 1]
    args = [expand(a, env).strip("'\"") for a in toks[start:]]
    dest, pos, i = None, [], 0
    while i < len(args):
        a = args[i]
        if a in ("-t", "--target-directory") and i + 1 < len(args):
            dest, i = args[i + 1], i + 2
            continue
        if a.startswith("--target-directory="):
            dest = a.split("=", 1)[1]
        elif not a.startswith("-") or a == "-":
            pos.append(a)
        i += 1
    if dest is not None:
        into_dir = True
    elif len(pos) < 2:
        return pos                  # `cp a{,.bak}`: decide the token itself
    else:
        dest, pos = pos[-1], pos[:-1]
        where = dest if os.path.isabs(dest) or cwd == "?" \
            else os.path.join(cwd or root, dest)
        into_dir = len(pos) > 1 or dest.endswith("/") \
            or dest in (".", "..") or os.path.isdir(where)
    out = [os.path.join(dest, os.path.basename(s.rstrip("/")))
           for s in pos] if into_dir else [dest]
    return out + (pos if verb == "mv" else [])


def bash_write_targets(cmd: str) -> list:
    """Best-effort list of paths this command would write. See the
    module docstring for what is intentionally out of scope.

    v8.1.16: a relative target is resolved against the segment's own
    working directory, tracked through `cd` INCREMENTALLY, per segment,
    exactly as assignments are (v8.1.13). Before this every relative
    path was decided against the repo root, so `cd /tmp && echo x >
    notes.txt` -- the Evaluator's contractual scratch reconstruction --
    was denied as a write to `<repo>/notes.txt`. Seven denials in one
    rebuild-v2 session, five aibench loops, and one plan that dropped
    its /tmp workflow to route around the net
    (journal/from-agentrl-retro-20260902.md problem 1,
    journal/from-aibench-retro-20260902.md problem 2a). Position is the
    rule, as it is for assignments: `echo x > Plan.md; cd /tmp` still
    decides Plan.md in the repo. A `cd` the hook cannot follow -- no
    argument, `-`, `~`, an unresolved `$` -- makes every LATER relative
    target undecidable, and those are dropped: the fail-OPEN the module
    docstring promises for expansion, asserted by a test.
    """
    out = []
    env = {}
    cwd = None              # None: repo root; "?": unknown after a cd
    root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
    m = HEREDOC.search(cmd)
    if m:
        cmd = cmd[:m.start()]
    cmd = QUOTED.sub(
        lambda q: "''" if _META.search(q.group(0)) else q.group(0), cmd)
    scopes = []
    for seg in shell_pieces(cmd):
        if seg == "(":
            scopes.append((cwd, dict(env)))
            continue
        if seg == ")":
            if scopes:
                cwd, env = scopes.pop()
            continue
        if not seg.strip():
            continue
        for name, val in ASSIGN.findall(seg):
            env[name] = expand(val, env)
        words = seg.split()
        head = words[0].lstrip("(") if words else ""
        if head in ("cd", "pushd"):
            cwd = follow_cd(words, env, cwd, root)
            continue
        hits = []                # this segment's targets, unexpanded
        hits += REDIRECT.findall(seg)
        m = DD_OF.search(seg)
        if m:
            hits.append(m.group(1))
        # Redirects are not arguments. Strip them before ANY positional
        # reasoning (v8.1.9c). REDIR_TOK guarded only the ALL_ARG branch,
        # so `cp -a a.log /tmp/b.log 2>/dev/null` handed `2>/dev/null` to
        # the trailing-argument rule as its destination -- the third
        # false-positive escalation of this loop, and the second to kill
        # an Evaluator audit. It also LEAKED: in
        # `cp a.txt Architecture.md > /dev/null` the trailing argument is
        # `/dev/null`, which the sink filter below then drops, so the
        # write to a core file was never decided at all.
        toks = []
        drop_next = False
        for t in seg.split():
            if drop_next:                    # `> foo`: foo is the target
                drop_next = False
                continue
            if REDIR_TOK.match(t):
                drop_next = bool(BARE_REDIR.fullmatch(t))
                continue                     # REDIRECT's job either way
            toks.append(t)
        if COPY_CMDS.match(seg) and len(toks) > 1:
            hits += copy_targets(toks, env, cwd, root)
        elif LAST_ARG_CMDS.match(seg) and len(toks) > 1:
            # sed -i / install / truncate: the destination or edited
            # file is the trailing argument.
            if toks[0] != "sed" or any(t.startswith("-i") for t in toks):
                hits.append(toks[-1])
        elif ALL_ARG_CMDS.match(seg):
            for t in toks[1:]:
                if not t.startswith("-"):
                    hits.append(t)
        for t in hits:
            # v8.1.18: shell grouping is not a path. `( ... | tee
            # logs/latest.log ) | tail -40` -- the ticket format's own
            # Run Command shape, wrapped in a subshell -- handed `)` to
            # the role decision as a write target outside the Boundary
            # (journal/retro-20261015-cross-project.md, A3: DF 10-10,
            # JEV loop 1). Brackets glued to a token are stripped from
            # its ends; a token that was nothing but brackets is dropped.
            t = expand(t, env).strip("'\"").lstrip("({").rstrip(")}")
            if not t:
                continue
            if cwd and t and not os.path.isabs(t):
                if cwd == "?":
                    continue           # undecidable cwd: fail OPEN
                t = os.path.join(cwd, t)
            out.append(t)
    # /dev/null is a sink, writable by definition — never a target worth
    # deciding (v8.1.9b, same incident as REDIR_TOK). A token that still
    # carries a `$` never resolved (v8.1.13); deciding it would decide a
    # path that does not exist under any name the shell will use.
    return [t for t in (t.strip("'\"") for t in out)
            if t and t != "/dev/null" and "$" not in t]


GIT_ENV = re.compile(r"(?<![\w$])(GIT_(?:DIR|WORK_TREE|INDEX_FILE|"
                     r"OBJECT_DIRECTORY|COMMON_DIR))="
                     r"(\"[^\"]*\"|'[^']*'|[^\s;|&<>)]*)")


def git_env_denied(cmd: str) -> str:
    """The git location variable this command sets to a repository that
    is not scratch, or "" (preview.7).

    twaiOcrV2 e06: a Planner ran the suite on /tmp copies with GIT_DIR
    exported at the worktree's git directory. Tests that build their own
    repository (`git init`, `git commit`) then wrote into the real one:
    27 commits on the loop branch, a fixture index, `core.worktree` in
    the shared config. The command was `pytest`; the git calls ran inside
    it, where the hook cannot see. So the variable is the decision: set
    to a /tmp repository it is scratch; set anywhere else, or to anything
    unresolved, it is denied. A quoted span or a heredoc body that merely
    mentions it is data."""
    m = HEREDOC.search(cmd)
    if m:
        cmd = cmd[:m.start()]
    quoted = [q.span() for q in QUOTED.finditer(cmd)]
    for g in GIT_ENV.finditer(cmd):
        if any(a <= g.start() < b for a, b in quoted):
            continue
        val = g.group(2).strip("'\"")
        if not val or "$" in val or "`" in val or not is_scratch(val):
            return g.group(1)
    return ""


def git_write_denied(cmd: str) -> str:
    """The git write subcommand this command would run against THIS
    repository, or "" when there is none.

    v8.1.18: a git write is decided on the repository it acts on. The
    net used to match the subcommand anywhere in the command, so a
    `git init && git add . && git commit` in a /tmp scratch clone -- the
    Evaluator reconstructing a prior state, which its contract requires;
    a Planner probing a dependency's pinned revision -- was denied
    "driver-only" in three deployments, twice killing the audit that
    had been bought (journal/retro-20261015-cross-project.md, A2b: EBFT
    M5c x2, DF 10-10 x2, JEV loop 2). loop-protocol.md section 3 has
    said since v8.1.9 that scratch is outside the matrix; the git net
    was the one place that never heard.

    Per segment, like the target scan: a `cd` is followed with the same
    rule (follow_cd), `git -C <tree>` names the tree explicitly, and a
    tree that resolves to scratch (is_scratch: outside the repo AND
    under /tmp) is not this repository. `push` is denied everywhere --
    a scratch clone can still push to a real remote. Fail-CLOSED on
    anything unresolved: a quoted or `$`-carrying tree, a `cd` the hook
    cannot follow, all decide as the project tree.
    """
    m = HEREDOC.search(cmd)
    if m:
        cmd = cmd[:m.start()]
    scrubbed = GIT_READONLY.sub(" ", QUOTED.sub(" ", cmd))
    env, cwd = {}, None
    root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
    scopes = []
    for seg in shell_pieces(scrubbed):
        if seg == "(":
            scopes.append((cwd, dict(env)))
            continue
        if seg == ")":
            if scopes:
                cwd, env = scopes.pop()
            continue
        words = seg.split()
        if not words:
            continue
        for name, val in ASSIGN.findall(seg):
            env[name] = expand(val, env)
        head = words[0].lstrip("(")
        if head in ("cd", "pushd"):
            cwd = follow_cd(words, env, cwd, root)
            continue
        hit = GIT_WRITE.search(seg)
        if not hit:
            continue
        sub = hit.group(1)
        if sub == "push":
            return sub
        c = GIT_C.search(seg)
        tree = expand(c.group(1), env) if c else (cwd or root)
        if tree == "?" or "$" in tree:
            return sub                          # unresolved: this repo
        if not os.path.isabs(tree):
            tree = os.path.join(root if cwd in (None, "?") else cwd, tree)
        if is_scratch(tree):
            continue
        return sub
    return ""


def check_write(role: str, rel: str, boundary: list):
    """Role decision for one path. Returns a denial message or None.

    Shared by the Write/Edit branch and the Bash target scan so the two
    can never drift apart.
    """
    if is_protected_always(rel):
        return "Goal/ledger/state files are user- or driver-owned."
    if is_machinery(rel):
        return ("The loop's own machinery (.claude/, .git/) is not a "
                "session's to write.")
    # preview.9: the owner's decided design, at the project root.
    if role == "pair":
        # with the user: code, tests, core files and Design.md. The
        # driver's record stays the driver's.
        return ("journal/ is the driver's record; `loop.py pair end` "
                "writes this session's." if rel.startswith("journal/")
                else None)
    if rel == "design.md":
        return ("Design.md is the owner's design; it changes with them, "
                "in [discuss] or [pair], never in a session of the loop.")
    base = rel.rsplit("/", 1)[-1]
    if role == "strategist":
        if rel in STRATEGIST_FILES:
            return None
        return ("Strategist writes only Experiment.md or strategy.json "
                "at the project root.")
    if base in STRATEGIST_FILES:
        return ("Experiment.md / strategy.json are the Strategist's; the "
                "experiment contract is frozen once reviewed.")
    if role == "evaluator":
        if rel.rsplit("/", 1)[-1] not in ("evaluation.md", "verdict.json"):
            return "Evaluator writes only Evaluation.md/verdict.json."
        return None
    if role == "generator":
        if is_core(rel):
            return "Core files are read-only to the Generator."
        # 8.2.3: an empty Boundary admits nothing but logs/. It used
        # to switch the check off, so a ticket with no Boundary field
        # could write verdict.json, Evaluation.md and this hook.
        if not in_boundary(rel, boundary):
            return (f"'{rel}' is outside your ticket Boundary."
                    if boundary else
                    f"This ticket has no Boundary, so '{rel}' is outside "
                    f"it.")
        return None
    if role == "planner":
        # 8.4.0-preview: Concept.md is the user's direction, changed only
        # in [init] / [discuss] with the user present.
        if rel == "concept.md":
            return ("Concept.md is the user's direction; change it in "
                    "[discuss], not in a plan.")
        # v8.1.1: a nested CLAUDE.md is Planner Read/Write/CREATE per
        # phase-authority.md. The blanket src//tests/ denial made the
        # planned module conventions unreachable and forced them into a
        # skill file instead -- the hook contradicting the matrix it
        # exists to enforce.
        if rel.startswith(("src/", "tests/")) and \
                rel.rsplit("/", 1)[-1] != "claude.md":
            return ("Planner never edits src/ or tests/ — re-dispatch "
                    "a Generator instead.")
        if rel.startswith("docs/") and not rel.endswith("deviations.md"):
            return ("docs/ originals are user-maintained "
                    "(DEVIATIONS.md append is the exception).")
        return None
    # 8.2.3: a role this matrix does not know is denied, not waved
    # through -- a misspelled CDD_ROLE was unrestricted.
    return f"Unknown CDD_ROLE '{role}': no write authority."


def boundary_env() -> list:
    """CDD_BOUNDARY as comparable path prefixes.

    v8.1.3: strip markdown/quote wrapping per entry. The Planner writes
    the ticket field as markdown -- ``**Boundary:** `src/a.py`,
    `tests/b.py` `` -- and loop.py passes it through verbatim, so every
    entry used to arrive backticked and none of the comparisons in
    in_boundary() could match. A non-empty Boundary that matches nothing
    is a silent global write ban that reports itself as a Boundary
    breach; the first real loop (2026-07-30) escalated on ticket 1 with
    every Write denied. Tolerance belongs here rather than at the
    dispatch site because this is the sole consumer of the variable and
    the place that does the matching, so a hand-set env var and the
    control tower are covered too.
    """
    return [e for e in (b.strip().strip("`'\"").strip()
                        .replace("\\", "/").lower()
                        for b in os.environ.get("CDD_BOUNDARY",
                                                "").split(","))
            if e]


def hold_interactive(root: str) -> None:
    """The user's own session (`[init]`, the Ask phase, `[discuss]`,
    `[retro]`, a pair session after its end): the authority matrix does
    not apply -- the human supervises -- but what the user FORBADE does.

    preview.14. The documents said the forbid lists bind every session;
    this hook left before reading them whenever CDD_ROLE was unset, so
    a private directory was open to every interactive session of the
    project and the user had been told the hook held it
    (journal/retro-20261210.md, problem 3). Never fails closed here: a
    call this cannot parse is the user's own, and goes through.

    `forbid_text` is not applied to the calls that WRITE the lists
    (Goal.md, .claude/cdd.json, a `loop.py` command): the Goal Setter
    could otherwise never edit the goal that holds the string.
    """
    global CALL_SUMMARY
    if not any(goal_forbid(root, also_write=True)):
        sys.exit(0)
    try:
        call = json.loads(sys.stdin.read())
        raw_name = (call.get("toolCall") or {}).get("name", "") \
            if VIA == "agy" and "toolCall" in call \
            else call.get("tool_name", "")
        raw_args = (call.get("toolCall") or {}).get("args") \
            if VIA == "agy" and "toolCall" in call \
            else call.get("tool_input")
        tool, tin = as_claude_call(call)
    except Exception:
        sys.exit(0)
    tin = tin if isinstance(tin, dict) else {}
    cmd = tin.get("command") if tool == "Bash" else ""
    cmd = cmd if isinstance(cmd, str) else ""
    path = tin.get("file_path", tin.get("notebook_path", "")) \
        if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit") else ""
    path = path if isinstance(path, str) else ""
    lists = os.path.basename(path) in ("Goal.md", "cdd.json") \
        or bool(re.search(r"\bloop\.py\b", cmd))
    CALL_SUMMARY = f"{raw_name}: " + json.dumps(raw_args)[:20000]
    why = forbid_problem(raw_name, raw_args, root, record=lists,
                         traces=False)
    if why:
        deny(f"{why}. The user set it (Goal.md, or .claude/cdd.json); "
             f"it binds every session, this one included.",
             net="forbid", token=why)
    targets = [path] if path else []
    if cmd:
        m = HEREDOC.search(strip_comments(cmd))
        body = strip_comments(cmd)
        targets = bash_write_targets(body[:m.start()] if m else body)
    for t in targets:
        if is_scratch(t):
            continue
        fw = forbid_write_problem(t)
        if fw:
            deny(f"{fw}. The user set it (Goal.md, or .claude/cdd.json); "
                 f"it binds every session, this one included.",
                 net="forbid", token=norm(t))
    sys.exit(0)


def main() -> None:
    role = os.environ.get("CDD_ROLE", "").strip().lower()
    if not role:               # interactive session: human supervises
        # preview.10: except a [pair] session, which changes code with
        # the user watching the result, not the diff. `loop.py pair
        # start` leaves the marker; the session may write and commit, and
        # is held to what binds every session of the project.
        root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
        if not os.path.isfile(os.path.join(root, "pair-state.json")):
            os.environ["CDD_ROLE"] = "interactive"
            hold_interactive(root)                         # preview.14
        role = os.environ["CDD_ROLE"] = "pair"    # what a denial names

    # 8.2.3: input the hook cannot read is DENIED. Unparseable stdin
    # exited 0, and a tool_input of the wrong type raised and exited 1
    # -- which the CLI treats as "hook failed", not as a denial, and
    # nothing was logged.
    global CALL_SUMMARY
    try:
        raw_in = sys.stdin.read()
        call = json.loads(raw_in)
    except Exception:
        CALL_SUMMARY = "(unreadable hook input)"
        deny("The hook could not read this tool call.", net="input")
    if not isinstance(call, dict):
        CALL_SUMMARY = "(malformed hook input) " + raw_in[:200]
        deny("The hook could not read this tool call.", net="input")
    raw_name = (call.get("toolCall") or {}).get("name", "") \
        if VIA == "agy" and "toolCall" in call else call.get("tool_name", "")
    raw_args = (call.get("toolCall") or {}).get("args") \
        if VIA == "agy" and "toolCall" in call else call.get("tool_input")
    tool, tin = as_claude_call(call)                       # 8.3.0
    record = tool in ("Write", "Edit", "MultiEdit") and isinstance(tin, dict) \
        and os.path.basename(str(tin.get("file_path", ""))) \
        in PAPERS                                          # preview.6
    why = forbid_problem(raw_name, raw_args, os.environ.get(
        "CLAUDE_PROJECT_DIR", os.getcwd()), record)        # preview.2
    if why:
        # the command or path itself (the whole envelope cut at 300
        # characters lost the command in the first live denial)
        # (whole: the log line is cut at 300, logs/denials/<stamp>.txt keeps
        # the rest -- preview.4 live, a 600-character cut hid which part
        # of a long audit command was denied)
        CALL_SUMMARY = f"{raw_name}: " + json.dumps(raw_args)[:20000]
        deny(f"{why}. The user set it (Goal.md, or .claude/cdd.json); "
             f"it binds every session.", net="forbid", token=why)
    if tool is None and role == "pair":
        sys.exit(0)             # the user's own session, their own tools
    if tool is None:
        # preview.15: its arguments, not the envelope (22 such denials in
        # one project could not be judged afterwards)
        CALL_SUMMARY = f"{tin}: (unmapped tool) " \
            + json.dumps(raw_args)[:2000]
        deny(f"Tool '{tin}' is not one the CDD hook knows; a loop role "
             f"may not use it under {VIA or 'this CLI'}.",
             net="tool", token=str(tin))
    if tool == "":
        sys.exit(0)                     # a read-only tool
    tin = {} if tin is None else tin
    path_arg = tin.get("file_path", tin.get("notebook_path", "")) \
        if isinstance(tin, dict) else None
    if not isinstance(call, dict) or not isinstance(tin, dict) \
            or not isinstance(tin.get("command", ""), str) \
            or not isinstance(path_arg, str):
        CALL_SUMMARY = "(malformed hook input) " + raw_in[:200]
        deny("The hook could not read this tool call.", net="input")
    CALL_SUMMARY = (f"{tool}: " + str(tin.get("command")
                                      or tin.get("file_path")
                                      or tin.get("notebook_path") or ""))

    # ---- Bash: block git mutations for every agent role -------------
    if tool == "Bash":
        cmd = strip_comments(tin.get("command", ""))   # 8.2.1
        # A heredoc BODY is data, not shell — for EVERY scan on this
        # branch, not only the target scan. v8.1.13: the truncation
        # lived inside bash_write_targets(), so the git net and the
        # loose net still read the body as commands, and a Planner
        # writing the file it owns with `cat > Plan.md <<'PLANEOF'` was
        # denied "Git write commands are driver-only" because prose in
        # the plan put `git` and a subcommand word on one line
        # (2026-08-19 03:02). Same fail-closed-on-data defect v8.1.11
        # fixed in one place and not the other; CALL_SUMMARY still
        # carries the whole command, so the denial log is unchanged.
        m = HEREDOC.search(cmd)
        if m:
            cmd = cmd[:m.start()]
        # Scrub the LISTING forms of subcommands whose names also name a
        # write, then test what is left. `git tag` with no argument
        # lists tags; `git tag v1.0` creates one. GIT_WRITE cannot tell
        # them apart because it matches a keyword anywhere after `git`,
        # so a read-only provenance batch ending `git tag | head` was
        # denied -- the second false positive of this class in one loop,
        # and it again ended an Evaluator audit mid-flight.
        #
        # A QUOTED SPAN IS DATA TOO, and on this scan every one of them
        # is (v8.1.14). The heredoc rule above is the same rule; the
        # target scan already blanks the quoted spans that carry shell
        # metacharacters (`QUOTED`, v8.1.9b). What was never blanked is
        # a quoted span with no metacharacters, because there it may BE
        # a target (`tee 'Plan.md'`). Here it cannot be anything: `git`
        # is a command only where the shell would execute it, and inside
        # quotes it is an argument. So a read-only Evaluator orienting
        # itself with
        #   ... && echo "--- git worktree ---" && git worktree list
        # was denied "Git write commands are driver-only" on the ECHO
        # LABEL -- the real `git worktree list` was scrubbed correctly by
        # GIT_READONLY, and the decoration next to it was not
        # (2026-08-19 06:17). It killed contract review round 3 of an
        # aibench loop, which the driver then read as REVISE, which used
        # up the last revision and escalated a plan nothing had reviewed.
        # Sixth false positive of the decide-on-text class; `grep "git
        # commit" logs/x` is the same shape and was equally denied.
        #
        # Fails OPEN on `sh -c "git push"` and `eval "git add -A"`. That
        # is an interpreter escape, out of scope by the module docstring
        # exactly like `python3 -c`, and it is asserted as a known hole
        # in tests/test_hook.py rather than left to be discovered.
        #
        # v8.1.18: decided per segment, on the repository the command
        # acts on -- see git_write_denied(). The heredoc truncation and
        # both scrubs above are applied inside it.
        sub = git_write_denied(cmd)
        if sub == "push" and role == "pair":
            deny("A pair session commits; pushing is the user's.",
                 net="git", token=sub)
        if sub and role != "pair":
            deny("Git write commands are driver-only in loop mode.",
                 net="git", token=sub)
        own = ruler_by_hand(cmd, root) if role == "pair" else ""
        if own:                                             # preview.16
            deny(f"An exploration is open: the driver runs the ruler "
                 f"(`{own}`) and books every try, a quick fix too. Commit "
                 f"the script, then `python3 .claude/driver/loop.py pair "
                 f"run --try \"<what is different>\" -- <command with "
                 f"{{out}}>`; `pair wait` prints every number, and the "
                 f"outputs stay in trials/<n>/ to compare.",
                 net="ruler", token=own)
        var = git_env_denied(cmd)                          # preview.7
        if var:
            deny(f"Setting {var} points git -- and every program this "
                 f"command runs that calls git, a test suite included -- "
                 f"at a repository the hook cannot see. To run something "
                 f"on a copy, copy the tree without .git (`cp -r` then "
                 f"`rm -rf <copy>/.git`), or point {var} under /tmp.",
                 net="git", token=var)
        # Loose net for the driver/user-owned files, kept alongside the
        # precise scan below for the cases quoting or expansion can hide
        # a target from it (`cp goal.json{,.bak}`).
        #
        # v8.1.9 narrowed it twice, because as written it denied by mere
        # CO-OCCURRENCE anywhere in the command string:
        #   * redirects are gone from the verb list. `>` matched the `>`
        #     of `2>&1`, so `cat goal.json 2>&1` was a denied "write" to
        #     a protected file. It killed a read-only Evaluator audit
        #     mid-loop on 2026-08-02. Nothing is lost: the precise scan
        #     below denies `echo x > goal.json` BY TARGET, and it is
        #     strictly better at it — the only case this net could add is
        #     an expanded path (`> $F`), which does not contain the
        #     filename either, so it never caught that one.
        #   * the test is per shell segment now. Otherwise a legal Run
        #     Command that merely NAMES the goal and tees elsewhere —
        #     `python3 x.py --goal goal.json 2>&1 | tee logs/latest.log`
        #     — was denied for every role, because `goal.json` and `tee`
        #     both appeared somewhere in it.
        # Over-denial is still the safe direction, but it is not free:
        # each false positive costs a whole paid session and reads to
        # the loop as a failure (journal/from-aibench-retro-20260802.md).
        #
        # v8.1.16: quoted spans are DATA here too, as on the git net
        # (v8.1.14). This net tested the raw string, so a read-only
        # `grep -n "rm -rf\|shutil\." ... loop-state.json` was denied
        # because its SEARCH PATTERN contains `rm` -- and the `|` inside
        # the pattern had split the segment as well. It stopped the
        # agentRl train-v1 loop at iteration 11
        # (journal/from-agentrl-retro-20260902.md, problem 1). Nothing is
        # lost: a quoted TARGET (`tee "goal.json"`) is decided by the
        # precise scan below, which keeps the quoted spans that can be
        # one.
        for seg in SEGMENT.split(QUOTED.sub(" ", cmd).lower()):
            named = [p for p in PROTECTED_ALWAYS if p in seg]
            # 8.2.3: `cp` left this list. Its destination is decided
            # exactly by copy_targets(); here it denied every read of a
            # protected file that happened to be a copy.
            if named and re.search(
                    r"(\btee\b|\bsed\s+-i|\bmv\b|\brm\b)", seg):
                deny("Goal/ledger/state files are user- or driver-owned.",
                     net="loose", token=named[0])
        # v8.1: apply the SAME role decision as Write/Edit to the paths a
        # shell command would write. Previously core files and ticket
        # Boundaries were unguarded on this branch, so `echo x >
        # Architecture.md` sailed through for every role.
        boundary = boundary_env()
        for target in bash_write_targets(cmd):
            rel = norm(target)
            # preview.15: before the line below -- from a worktree the
            # project's data is outside the repo, in the primary tree
            fw = "" if is_scratch(target) else forbid_write_problem(target)
            if rel.startswith("..") and not fw:
                continue          # outside the repo: VM's problem, not ours
            if role not in KNOWN_ROLES:
                deny(f"Unknown CDD_ROLE '{role}': no write authority. "
                     f"(shell write to '{rel}')", net="target", token=rel)
            if rel.startswith("logs/") or rel == "logs":
                continue          # gitignored runtime output; the roles
                                  # that execute a Run Command tee here
            if fw:                                          # preview.2
                deny(f"{fw} (shell write to '{rel}')", net="forbid",
                     token=rel)
            msg = check_write(role, rel, boundary)
            if not msg:
                continue
            if hard_write(rel):
                deny(f"{msg} (shell write to '{rel}')",
                     net="target", token=rel)
            log_only(f"{msg} (shell write to '{rel}')", rel)  # 8.4.0-preview
        sys.exit(0)

    # ---- Write/Edit family -------------------------------------------
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        raw = tin.get("file_path", tin.get("notebook_path", ""))
        if is_scratch(raw):
            sys.exit(0)       # /tmp: the Bash branch already allows it
        rel = norm(raw)
        if role not in KNOWN_ROLES:
            deny(f"Unknown CDD_ROLE '{role}': no write authority.",
                 net="write", token=rel)
        # 8.2.3: logs/ is writable through Write exactly as it is
        # through the shell (above).
        if rel.startswith("logs/") or rel == "logs":
            sys.exit(0)
        fw = forbid_write_problem(raw)                      # preview.2
        if fw:
            deny(fw, net="forbid", token=rel)
        msg = check_write(role, rel, boundary_env())
        if msg:
            deny(msg, net="write", token=rel)
        sys.exit(0)

    sys.exit(0)


def run(argv: list) -> None:
    """Entry point. 8.3.0: `--via cursor|agy` names the calling CLI.

    Every allow under `--via` prints a JSON object, the CLI's "no
    opinion", so an interactive session keeps its own permission rules:
    `{}` to Cursor (whose failClosed blocks an allow that prints
    nothing), `{"decision": "ask"}` to agy (which reads `{}` as a
    denial; `ask` runs the tool under --dangerously-skip-permissions).
    Under Cursor the hook is also reached through `.claude/settings.json`
    (Cursor loads Claude's hooks, but ignores `onFailure`); that call
    stands aside when `.cursor/hooks.json` wires the hook, so a call is
    decided -- and a denial logged -- once.
    """
    global VIA
    if "--via" in argv:
        i = argv.index("--via")
        VIA = argv[i + 1] if i + 1 < len(argv) else ""
        # agy runs a hook in the directory holding hooks.json
        if VIA == "agy" and "CLAUDE_PROJECT_DIR" not in os.environ \
                and os.path.basename(os.getcwd()) == ".agents":
            os.environ["CLAUDE_PROJECT_DIR"] = os.path.dirname(os.getcwd())
    elif os.environ.get("CURSOR_VERSION"):
        root = os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd())
        try:
            with open(os.path.join(root, ".cursor", "hooks.json")) as fh:
                if "enforce_authority.py" in fh.read():
                    sys.exit(0)
        except OSError:
            pass
    try:
        main()
    except SystemExit as done:
        if done.code == 3:                  # agy denial, already printed
            sys.exit(0)
        if done.code in (0, None) and VIA == "cursor":
            print("{}")
        elif done.code in (0, None) and VIA == "agy":
            print(json.dumps({"decision": "ask"}))
        raise


if __name__ == "__main__":
    run(sys.argv[1:])
