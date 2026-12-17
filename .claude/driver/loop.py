#!/usr/bin/env python3
"""CDD loop driver — deterministic orchestrator (reference impl).

Design: docs/loop-orchestration-design.md. The driver is deliberately
dumb: it spawns fresh headless Claude sessions per phase, parses their
JSON artifacts, branches on verdicts, enforces budgets, and owns all
long-running processes and git commits. LLM intelligence lives inside
the sessions; control flow lives here, where it is auditable.

Anything rule-bound is decided here, never by a model. Five gates run
before anything is spent, and three more once there is a plan or a
ticket to judge:

  * machinery()      -- the loop's own parts are installed, wired, and
                        the hook denies what it must (8.2.2)
  * validate_goal()  -- the goal contract is well-formed
  * require_isolation() -- the loop runs in its own worktree
  * preflight()      -- environment preconditions, before any model call
  * evidence_gate()  -- no criterion reads a file that already exists (8.1.12)

  * plan_problems()  -- one ticket owns each criterion's evidence
                        (8.1.6); every ticket has a Boundary and no
                        placeholder Output (8.2.2, 8.2.3)
  * check_criteria() -- goal.json criteria, read straight off disk,
                        and only once their owner has run (criteria_due,
                        8.1.12)
  * output_gaps()    -- a ticket's Output files, its Run Command's log
                        and the criteria it owns are on disk before any
                        audit is bought (8.1.16)

Usage:
    python3 .claude/driver/loop.py start      # worktree + detached driver
    python3 .claude/driver/loop.py status     # what is happening now
    python3 .claude/driver/loop.py stop       # stop the driver; start resumes
    python3 .claude/driver/loop.py check      # run gates only, then exit
    python3 .claude/driver/loop.py findings   # what is new since the sign-off
    python3 .claude/driver/loop.py pause-after "<ticket>"  # stop after it
    python3 .claude/driver/loop.py note "<text>"      # record a manual change
    python3 .claude/driver/loop.py signoff accept|caveats|reject "<words>"
    python3 .claude/driver/loop.py init       # ask this project's defaults,
                                              # check the CLIs (8.3.0/8.3.1)
    python3 .claude/driver/loop.py            # run in the foreground
    python3 .claude/driver/loop.py --here     # allow the primary worktree

`start` is the entry point: it creates the loop's worktree, launches the
driver detached (output in logs/driver.log) and prints where to watch.
Running loop.py bare is the same driver in the foreground.

Requires: Goal.md (written with the user in the [loop] Ask phase), Claude Code
CLI on PATH, git. Python 3.9+, stdlib only. A role may run on Cursor's
`agent` or Antigravity's `agy` instead (8.3.0; see other_cli()).
"""
import contextlib
import glob
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import math
import operator
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import ruler                  # what scores an output (preview.15)
import views                  # the owner's status page (preview.9)

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR", ".")).resolve()
# 8.4.0-preview: two contracts, one per level, each a markdown file with
# one `## Contract` json block (no goal.json). Goal.md is the human's and
# frozen for every session; Experiment.md is the Strategist's, frozen once
# reviewed. Findings.md is what the project knows; only the driver writes
# it. goal-state.json is the outer driver's state.
GOAL_MD = ROOT / "Goal.md"
EXPERIMENT = ROOT / "Experiment.md"
STRATEGY = ROOT / "strategy.json"
GSTATE = ROOT / "goal-state.json"
FINDINGS = ROOT / "Findings.md"
STATE = ROOT / "loop-state.json"
LEDGER = ROOT / "ledger.jsonl"
EVENTS = ROOT / "events.jsonl"
VERDICT = ROOT / "verdict.json"
APPROVALS = ROOT / "approvals"
AGENTS = ROOT / ".claude" / "agents"
SETTINGS = ROOT / ".claude" / "settings.json"
NOTIFY = ROOT / ".claude" / "driver" / "notify.sh"  # optional plug-in

# v8.1.16: FULL model IDs, version included -- never a bare tier alias.
# An alias ("opus") resolves to whatever the CLI considers current on
# the day, so two loops a month apart ran different models under one
# name and the journal could not say which. The Ask phase asks the user
# for each role's model and writes the answer into goal.json `models`;
# validate_goal() refuses an alias. These are the fallbacks the Ask
# phase proposes, and the tiering follows the retros: the Evaluator is
# the component that pays for itself, the Monitor runs every few
# minutes and must be cheap (journal/from-agentrl-retro-20260902.md,
# rec 8).
# v8.1.18: the defaults are what the seven 2026-10-15 deployments actually
# ran -- opus-5-5 / sonnet-5-5 for Planner-Evaluator / Generator (every
# deployment that switched the Generator to sonnet-5-5 reported zero
# Generator-side defects at about half the cost), haiku-4-5 for the
# Monitor (six of seven). goal.json `models` always wins; these apply
# only when a role is not named there (retro-20261015, C7).
DEFAULT_MODELS = {"strategist": "claude-opus-5-5",
                  "planner": "claude-opus-5-5",
                  "generator": "claude-sonnet-5-5",
                  "evaluator": "claude-opus-5-5"}
# v8.1.17: reasoning effort per role, passed to the CLI as `--effort`.
# The Planner and Evaluator are read by every later session and pay
# for themselves in every retro; the Generator runs many short
# sessions; the Monitor runs every few minutes and must be cheap.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = {"strategist": "high", "planner": "high",
                  "generator": "medium", "evaluator": "high"}
# 8.2.1: optional per-tier overrides. `evaluator_audit` is the model
# and effort for the per-ticket Mode 2 audit ONLY -- never the first
# green, the final pass, contract review or adjudication, which stay on
# `evaluator`. The Evaluator was 53 % of one deployment's spend with
# the GPU idle for every minute of it (journal/from-opd-pipe-retro-
# 20261025.md, problem 6); this lets a loop buy the routine audit from
# a cheaper model and keep the expensive one where the colour changes.
MODEL_TIERS = ("evaluator_audit",)

# preview.3: a PANEL of evaluators at the five decisions that are
# expensive to get wrong (the user, 2026-12-04: "opus 5.5 + grok 4.7 +
# gemini" where the direction or the implementation matters, without
# the members fighting). Each member reviews blind, in its own snapshot
# of the tree, in parallel; the driver combines what they wrote by a
# fixed rule and never lets them argue:
#   goal / contract / first_green -- a member blocks only with evidence
#     the driver re-checks (a quote it finds, a command whose output it
#     reproduces); a concern without one reaches the Planner and the
#     user as advice;
#   declaration -- the majority decides, a tie is not a confirmation,
#     the minority is written into the final evaluation;
#   conclusion -- every member's audit is shown to the user.
# `models.panel` comes from .claude/cdd.json or Goal.md only -- never
# from Experiment.md, which an agent writes.
PANEL_POINTS = ("goal", "contract", "first_green", "declaration",
                "conclusion")
PANEL_PASS = {"goal": "OK", "contract": "OK", "first_green": "PASS"}
PANEL_SEVERITY = ("ESCALATE", "REPLAN", "REVISE", "RETRY")
PANEL_COPY_MAX = 200 * 1024 * 1024    # an ignored entry above: symlinked
PANEL_CMD_TIMEOUT = 120
PANEL_LOG = "logs/panel.jsonl"
# A quote of the text under review shows its wording, not a defect: every
# concern can quote what it criticises (the toy's second goal review: 9
# blockers, all "verified" by quoting Goal.md). Evidence is another file
# or a command.
PANEL_REVIEWED = {"goal": ("Goal.md",),
                  "contract": ("Plan.md", "Experiment.md", "Triage.md")}


def panel_models() -> list:
    """The panel's models when one is configured (two or more valid),
    else [] -- and then every decision runs on `models.evaluator` alone,
    exactly as before."""
    def table(d):
        v = d.get("models") if isinstance(d, dict) else None
        return v if isinstance(v, dict) else {}
    want = {**table(project_cfg()), **table(goal_cfg())}.get("panel")
    out = []
    for m in want if isinstance(want, list) else []:
        if isinstance(m, str) and not model_problem(m) and m not in out:
            out.append(m)
    return out if len(out) >= 2 else []


def panel_problem(models) -> str:
    """Why `models.panel` is unusable, or ""."""
    p = models.get("panel") if isinstance(models, dict) else None
    if p is None:
        return ""
    if not isinstance(p, list) or len(p) < 2:
        return "models.panel: list two or more evaluator models"
    bad = [model_problem(m) for m in p if model_problem(m)]
    return f"models.panel: {bad[0]}" if bad else ""


def session_choice(cfg: dict, role: str, tier: str = "") -> tuple:
    """(billing key, model, effort) for a dispatch. A tier falls back to
    its role when goal.json names nothing for it. 8.3.0: then to
    `.claude/cdd.json`, then to the built-in defaults."""
    key = f"{role}_{tier}" if tier else role
    proj = project_cfg()

    def table(d, k):            # machinery() asks before validate_goal()
        v = d.get(k)
        return v if isinstance(v, dict) else {}
    models = {**table(proj, "models"), **table(cfg, "models")}
    effort = {**table(proj, "effort"), **table(cfg, "effort")}
    if tier and key not in models and key not in effort:
        key = role
    model = models.get(key) or models.get(role, DEFAULT_MODELS[role])
    eff = effort.get(key) or effort.get(role, DEFAULT_EFFORT[role])
    return key, model, eff


# A full model ID: family, then a version -- `claude-opus-5`,
# `claude-fable-5-1`, `claude-haiku-4-5`. `opus`, `sonnet`, `haiku`,
# `claude-opus` and `default` are aliases and are rejected. 8.3.0: the
# Bedrock (`us.anthropic.claude-...-v1:0`) and Vertex
# (`claude-...@20251101`) spellings of a full ID are accepted; the
# pattern refused them, so a Bedrock or Vertex account could not start
# a loop at all.
MODEL_ID = re.compile(r"^(?:(?:[a-z]{2,6}\.)?anthropic\.)?"
                      r"claude-[a-z]+-\d[\w.-]*(?:@\d{8}|-v\d+:\d+)?$")

# 8.3.0: a role may run on another vendor's CLI, written
# `<backend>:<model>` -- `cursor:grok-4.7-high`,
# `agy:gemini-4-hydrogen-high`. No prefix is Claude. Each backend is the
# CLI it runs, the host its connectivity probe dials, and whether it
# reports what a session cost (neither other CLI does; see
# validate_goal()). Their behaviour is measured by cli_contract.sh.
BACKENDS = {"claude": ("claude", "api.anthropic.com"),
            "cursor": ("agent", "api2.cursor.sh"),
            "agy": ("agy", "www.googleapis.com")}
METERED = ("claude",)
OTHER_ID = re.compile(r"^[A-Za-z0-9][\w.-]*(?:\[[\w=,.-]*\])?$")
ALIASES = ("auto", "default")


def split_model(model: str) -> tuple:
    """(backend, the model as that CLI names it)."""
    head, sep, rest = str(model).partition(":")
    return (head, rest) if sep and head in BACKENDS else ("claude", model)


def model_problem(model) -> str:
    """Why `model` cannot be dispatched, or ""."""
    if not isinstance(model, str):
        return f"{model!r} is not a string"
    backend, m = split_model(model)
    if backend == "claude":
        return "" if MODEL_ID.match(m) else (
            f"{model!r} is not a full model ID with a version (bare tiers "
            f"like 'opus' are aliases and are refused; another CLI is "
            f"written {' or '.join(b + ':<model>' for b in BACKENDS if b != 'claude')})")
    if not OTHER_ID.match(m) or m.lower() in ALIASES:
        return (f"{model!r}: name the model as `{BACKENDS[backend][0]}` "
                f"lists it, not an alias like 'auto'")
    return ""


def backends_in_use(cfg: dict) -> list:
    """Every backend a role of this goal would be dispatched on."""
    seen = []
    for name in list(ROLES) + list(MODEL_TIERS):
        role, _, tier = name.partition("_")
        b = split_model(session_choice(cfg, role, tier)[1])[0]
        if b not in seen:
            seen.append(b)
    for m in panel_models():                                # preview.3
        if split_model(m)[0] not in seen:
            seen.append(split_model(m)[0])
    return seen

# 8.4.0-preview: the Strategist writes each experiment's contract; the
# LLM Monitor is gone (the driver's own checks watch a trial).
ROLES = ("strategist", "planner", "generator", "evaluator")
GOAL_TYPES = ("build", "modify", "experiment", "migrate", "merge")

# Pause before re-dispatching a session that died without output
# (v8.1.13). The fault this exists for is an overloaded upstream, so an
# instant retry is the one retry least likely to work. The offline suite
# sets it to 0.
SESSION_RETRY_SECONDS = 30

OPS = {">=": operator.ge, ">": operator.gt, "<=": operator.le,
       "<": operator.lt, "==": operator.eq, "!=": operator.ne}


# ---------- plumbing --------------------------------------------------

# 8.3.0: a project's own defaults, in `.claude/cdd.json` (written by
# `loop.py init`, never shipped, never overwritten by an upgrade).
# goal.json wins over it; it wins over the built-in defaults. Only keys
# something reads are accepted.
PROJECT_KEYS = ("timezone", "models", "effort", "budgets",
                "example_timeout_s",                    # preview.9
                "language", "forbid_read", "forbid_write",
                "forbid_text",                          # preview.14
                "ruler")                                # preview.15
FORBID_KEYS = ("forbid_read", "forbid_write", "forbid_text")


def project_cfg() -> dict:
    """`.claude/cdd.json`, or {} when there is none. machinery() refuses
    one that does not parse, so {} here never hides a broken file from
    a loop."""
    try:
        d = json.loads((ROOT / ".claude" / "cdd.json").read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def project_cfg_problems() -> list:
    """What is wrong with `.claude/cdd.json`; [] for none or no file."""
    path = ROOT / ".claude" / "cdd.json"
    if not path.exists():
        return []
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return [f"it does not parse ({exc})"]
    if not isinstance(d, dict):
        return ["it must be a JSON object"]
    out = [f"unknown key '{k}' (keys: {', '.join(PROJECT_KEYS)})"
           for k in d if k not in PROJECT_KEYS]
    tz = d.get("timezone")
    if tz is not None:
        try:
            ZoneInfo(str(tz))
        except Exception:
            out.append(f"timezone {tz!r} is not an IANA zone name "
                       f"(e.g. 'Asia/Taipei', 'Europe/Berlin', 'UTC')")
    for k in ("models", "effort", "budgets"):
        if k in d and not isinstance(d[k], dict):
            out.append(f"{k} must be an object")
    for role, m in (d.get("models") or {}).items():
        if role == "panel":                                 # preview.3
            if panel_problem(d["models"]):
                out.append(panel_problem(d["models"]))
        elif model_problem(m):
            out.append(f"models.{role}: {model_problem(m)}")
    for k, v in (d.get("budgets") or {}).items():
        if not is_number(v):
            out.append(f"budgets.{k}: {v!r} is not a number")
    if "example_timeout_s" in d and not (
            is_number(d["example_timeout_s"]) and d["example_timeout_s"] > 0):
        out.append("example_timeout_s must be a positive number of seconds")
    for k in FORBID_KEYS:                                   # preview.14
        v = d.get(k, [])
        if not isinstance(v, list) or not all(
                isinstance(x, str) and x.strip() for x in v):
            out.append(f"{k}: a list of non-empty strings, or leave it out")
    if "ruler" in d:                                        # preview.15
        out += ruler.problems(d["ruler"])
    if "language" in d and not (isinstance(d["language"], str)
                                and d["language"].strip()):
        out.append('language: a name such as "Traditional Chinese '
                   '(Taiwan)", or leave it out')
    return out


def clock_tz():
    """The project's zone, or None for the system's."""
    try:
        return ZoneInfo(str(project_cfg()["timezone"]))
    except Exception:
        return None


# v8.1.17: every timestamp the framework writes -- events, the journal
# record's name, the hook's denials log, the trace archive -- is on ONE
# clock. It was UTC here and naive local time in the hooks, so one loop's
# artifacts carried two clocks (user request, 2026-09-18). 8.3.0: that
# clock is `.claude/cdd.json` "timezone", else the system's; it was
# hard-wired to the maintainer's Asia/Taipei.
def now() -> str:
    tz = clock_tz()
    return (datetime.now(tz) if tz else datetime.now().astimezone()
            ).isoformat(timespec="seconds")


def clip(text: str, n: int, mark: str = " …") -> str:
    """At most `n` characters, `mark` included, cut at a word's end when
    one is near: Chinese has no spaces, and the last one may be three
    hundred characters back (preview.15)."""
    if len(text) <= n:
        return text
    head = text[:n - len(mark)]
    at = head.rfind(" ")
    return (head[:at] if at > len(head) - 40 else head) + mark


def _tail(text: str, n: int = 200) -> str:
    """The last n characters of a stderr, on one line, or nothing."""
    t = " ".join((text or "").split())
    return f" -- {t[-n:]}" if t else ""


def load(path: Path, default):
    """Read JSON. A corrupt file returns `default` -- callers that gate
    on the result MUST treat `default` as failure (fail-closed)."""
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return default


def save(path: Path, obj) -> None:
    """Replace `path` whole or not at all.

    8.2.2: this was `path.write_text(...)`, which truncates first. A
    driver killed mid-write left half a loop-state.json, and load()
    answers a corrupt file with its default.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    os.replace(tmp, path)


CONTRACT_BLOCK = re.compile(
    r"^##[ \t]+Contract[ \t]*\n(?:(?!^##[ \t]).)*?^```json[ \t]*\n(.*?)^```",
    re.M | re.S)


def contract_error(path: Path) -> str:
    """Why `path` holds no usable contract, or ""."""
    try:
        text = path.read_text()
    except OSError:
        return f"{path.name} not found"
    m = CONTRACT_BLOCK.search(text)
    if not m:
        return (f"{path.name} has no `## Contract` section with a ```json "
                f"block under it")
    try:
        d = json.loads(m.group(1))
    except ValueError as exc:
        return f"{path.name}: the Contract block is not valid JSON ({exc})"
    return "" if isinstance(d, dict) else \
        f"{path.name}: the Contract block must be a JSON object"


# preview.12: twaiOcrV2's g2-e14 contract had 112 criteria, 106 of them
# `>= 0` -- values the experiment only reports. Each was a line every
# reviewer read, a line of `status` and an event per check (8,534
# `criterion` events in one goal). One criterion now carries them all:
# `{"reports": ["a", "b"], "source": "<file>"}`, green when the file
# holds a value for every one. Read as `values_not_reported == 0`, so
# every function that takes a criterion takes this one. (preview.16: any
# value, where it had to be a number: a list of the methods compared
# read red in one project -- nothing is compared with a reported value,
# and `null` still says there is none.)
REPORTS = "values_not_reported"
MAX_CRITERIA = 12        # bars per experiment; a reports criterion is free
MAX_TICKETS = 8          # tickets still to run in one plan
MAX_REACHED = 15         # bars in a goal's `reached`


def norm_criterion(c):
    if isinstance(c, dict) and "reports" in c and "metric" not in c:
        return {"probe": "by construction: the count of listed values the "
                         "file does not hold", **c,
                "metric": REPORTS, "op": "==", "value": 0}
    return c


def reports_problem(c: dict, where: str) -> list:
    r = c.get("reports")
    if "reports" not in c:
        return []
    if not (isinstance(r, list) and r and len(set(map(str, r))) == len(r)
            and all(isinstance(x, str) and x.strip() for x in r)):
        return [f"{where}: `reports` is a non-empty list of distinct "
                f"value names"]
    return []


def size_limit(key: str, default: int):
    """A size cap, which Goal.md's or cdd.json's budgets may set."""
    v = {**(project_cfg().get("budgets") or {}),
         **((read_contract(GOAL_MD) or {}).get("budgets") or {})}.get(key)
    return v if is_number(v) and v > 0 else default


def read_contract(path: Path):
    """The `## Contract` json object of Goal.md / Experiment.md, or None.
    Deterministic: the first ```json block under the heading, strict."""
    if contract_error(path):
        return None
    d = json.loads(CONTRACT_BLOCK.search(path.read_text()).group(1))
    for k in ("criteria", "reached"):
        if isinstance(d, dict) and isinstance(d.get(k), list):
            d[k] = [norm_criterion(c) for c in d[k]]
    return d


def goal_cfg() -> dict:
    return read_contract(GOAL_MD) or {}


def forbid_list(key: str) -> list:
    """What the user forbade under `key`: the project's own list
    (`.claude/cdd.json`), then Goal.md's -- the union the hook holds
    (preview.14, journal/retro-20261210.md problems 3 and 4: a list
    that lived only in Goal.md bound nothing while the project was
    opened, between goals, or once a sign-off archived the file)."""
    out = []
    for src in (project_cfg(), goal_cfg()):
        v = src.get(key)
        out += [x for x in v if isinstance(x, str) and x
                and x not in out] if isinstance(v, list) else []
    return out


_HOOK = []


def hook_module():
    """The authority hook beside this file, imported: what it decides is
    asked of it, never written a second time here (preview.15)."""
    if not _HOOK:
        spec = importlib.util.spec_from_file_location(
            "cdd_authority_hook", Path(__file__).resolve().parents[1]
            / "hooks" / "enforce_authority.py")
        _HOOK.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(_HOOK[0])
    return _HOOK[0]


def forbid_tried() -> tuple:
    """(entries that hold nothing, entries that name nothing here): each
    path the user forbade, tried on the hook as they wrote it.

    preview.15 (journal/retro-20261217-twaiocrv2.md, problem 7.3):
    `init` printed "held by the hook" over an absolute entry that held
    nothing. A line that says a thing is held comes from trying it.
    """
    h, root = hook_module(), str(ROOT)
    was = os.environ.get("CLAUDE_PROJECT_DIR")
    os.environ["CLAUDE_PROJECT_DIR"] = root
    broken, absent = [], []
    try:
        for key in ("forbid_read", "forbid_write"):
            for e in forbid_list(key):
                f = h.forbid_entry(e, root)
                held = (h.forbid_write_problem(e) if key == "forbid_write"
                        else h.forbid_problem("Read", {"file_path": e}, root)
                        and h.forbid_problem("Bash", {
                            "command": f"cat {shlex.quote(e)}"}, root))
                if f == "." or not held:
                    broken.append(f"{key} `{e}` " + (
                        "is the whole project" if f == "." else
                        "holds nothing"))
                elif not any(h.on_disk(t, x) for t in h.trees(root)
                             for x in h.braces(f)):
                    absent.append(f"{key} `{e}`")
    finally:
        if was is None:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        else:
            os.environ["CLAUDE_PROJECT_DIR"] = was
    return broken, absent


def language_note() -> str:
    """preview.14: `.claude/cdd.json` "language" -- what the owner
    reads. One pair audit wrote five English entries into a Findings.md
    of thirty-seven in Traditional Chinese (journal/retro-20261210.md,
    R9). Only prose moves: what the driver parses stays as specified."""
    lang = project_cfg().get("language")
    if not (isinstance(lang, str) and lang.strip()):
        return ""
    return (f"\n\nThe owner reads {lang.strip()}. Write the prose a person "
            "reads in it: reasons, summaries, findings, what an experiment "
            "showed, questions. Keep exactly as specified whatever the "
            "driver parses or compares -- headings and field names (`### "
            "Phase N, Step M`, `**Boundary:**`, `## Contract`), JSON keys, "
            "verdict words (PASS, OK, REVISE, ...), the kind that opens a "
            "line (`defect:`, `fact:`, `question:`, `debt:`) -- and paths, "
            "commands and code.")


FORBID_SAID = {
    "forbid_read": "nobody opens, searches or lists it; a program may run "
                   "on it",
    "forbid_write": "nobody writes it",
    "forbid_text": "in no command, and in no file but a contract, a plan "
                   "or an audit"}


def forbid_note() -> str:
    """preview.16: told at the start, not found out by a denial. In one
    toy goal the Strategist, the Planner, the Generator and an Evaluator
    each listed the held-out directory and were refused."""
    out = []
    for k in FORBID_KEYS:
        v = forbid_list(k)
        if v:
            out.append(f"- {', '.join(f'`{x}`' for x in v[:12])}"
                       + (f" and {len(v) - 12} more (Goal.md, "
                          f".claude/cdd.json)" if len(v) > 12 else "")
                       + f": {FORBID_SAID[k]}")
    return ("\n\nForbidden by the user; the hook refuses any call that "
            "tries:\n" + "\n".join(out)) if out else ""


def experiment_cfg() -> dict:
    """The running experiment's contract, as the inner loop reads it.

    Models and effort are the human's choice (Goal.md, then cdd.json);
    the Strategist does not pick them. Budgets are clamped to what the
    goal has left (D6), recorded in goal-state.json when the experiment
    was frozen.
    """
    e = read_contract(EXPERIMENT) or {}
    g = goal_cfg()
    for k in ("models", "effort"):
        e[k] = dict(g.get(k) or {}) if isinstance(g.get(k), dict) else {}
    caps = (load(GSTATE, {}) or {}).get("caps") or {}
    b = e.get("budgets")
    if isinstance(b, dict):
        for k, cap in caps.items():
            if is_number(cap) and (not is_number(b.get(k)) or b[k] > cap):
                b[k] = cap
    return e


def state_file(st: dict) -> Path:
    """Where `st` lives: the outer driver's state, the experiment's, or
    (preview.2) a goal review's, which runs before any goal exists."""
    if st.get("panel_file"):                 # preview.3: a panel member
        return Path(st["panel_file"])
    if st.get("kind") == "review":
        return ROOT / "logs" / "goal-review-state.json"
    if st.get("kind") == "pair":                            # preview.10
        return ROOT / PAIR
    return GSTATE if st.get("kind") == "goal" else STATE


def load_state() -> dict:
    """This loop's state: a fresh one when no file exists, the file when
    it reads, and a refusal when it exists and does not.

    8.2.2: main() used load(STATE, <fresh>), so a corrupt file resumed
    as a NEW loop -- phase `plan`, iteration 0, spend 0 -- with the
    evidence gate skipped because the file exists.
    """
    if not STATE.exists():
        return {"phase": "plan", "iteration": 0, "replans": 0,
                "spent_usd": 0.0, "gpu_hours": 0.0, "criteria_green": [],
                "started_epoch": time.time(), "started": now(),
                "run_hours": 0.0, "run_epoch": None}
    st = load(STATE, None)
    if not isinstance(st, dict) or "phase" not in st:
        die(f"{STATE.name} exists but is not a readable loop state. "
            f"Resuming over it would start a new loop with the spend, "
            f"iteration and replan counters at zero.\n  Restore it "
            f"(events.jsonl and the journal record carry the phase, "
            f"iteration and spend), or remove it to start a new loop on "
            f"purpose.")
    return st


def event(kind: str, **kw) -> None:
    rec = {"ts": now(), "event": kind, **kw}
    with EVENTS.open("a") as f:
        f.write(json.dumps(rec) + "\n")
    if NOTIFY.exists():                       # pluggable: ntfy/telegram
        subprocess.run(["bash", str(NOTIFY), kind, json.dumps(rec)],
                       check=False)
    print(f"[{rec['ts']}] {kind}: {kw.get('detail', '')}")


def sh(cmd: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, cwd=ROOT, text=True,
                          capture_output=True, **kw)


_RUN = subprocess.run      # the guard's own: a test stub of the session
                          # process must not answer its git questions


def git_sh(cmd: str) -> subprocess.CompletedProcess:
    return _RUN(cmd, shell=True, cwd=ROOT, text=True, capture_output=True)


def git_marks() -> dict:
    """HEAD, the branch it is on, and the repository's config files'
    bytes, taken before a session; {} outside a repository."""
    head = git_sh("git rev-parse -q --verify HEAD").stdout.strip()
    if not head:
        return {}
    files = {}
    for opt, name in (("--git-common-dir", "config"),
                      ("--git-dir", "config.worktree")):
        d = git_sh(f"git rev-parse {opt}").stdout.strip()
        if d:
            f = (Path(d) if os.path.isabs(d) else ROOT / d) / name
            files[str(f)] = f.read_bytes() if f.exists() else None
    return {"head": head, "files": files,
            "ref": git_sh("git symbolic-ref -q HEAD").stdout.strip()}


def git_restore(before: dict, role: str) -> list:
    """Put the repository back where a session found it; return what was
    put back (preview.7).

    Sessions never write git, and the hook denies the commands that do,
    but not a program that runs git inside it. twaiOcrV2 e06: a Planner
    ran the suite with GIT_DIR pointing at the worktree; the suite's own
    `git init` / `git commit` put 27 commits on the loop branch and
    `core.worktree=/tmp/...` into the shared config, and the driver
    committed on top without a word. Config first: a stray
    `core.worktree` would aim every later git command at the wrong tree.
    The working tree is not touched (restore_tree() decides that for
    an audit); the index is reset to the restored HEAD, because the
    driver commits with `git add -A` and stray entries would go in."""
    if not before:
        return []
    done = []
    for path, data in before["files"].items():
        f = Path(path)
        now = f.read_bytes() if f.exists() else None
        if now != data:
            if data is None:
                f.unlink(missing_ok=True)
            else:
                f.write_bytes(data)
            done.append(f"{f.name} restored")
    ref = before["ref"]
    now_ref = git_sh("git symbolic-ref -q HEAD").stdout.strip()
    if ref and now_ref != ref:
        git_sh(f"git symbolic-ref HEAD {shlex.quote(ref)}")
        done.append(f"HEAD back on {ref} (was {now_ref or 'detached'})")
    tip = git_sh(f"git rev-parse -q --verify {shlex.quote(ref or 'HEAD')}"
             ).stdout.strip()
    if tip and tip != before["head"]:
        n = git_sh(f"git rev-list --count {before['head']}..{tip}"
                   ).stdout.strip()
        if ref:
            git_sh(f"git update-ref {shlex.quote(ref)} {before['head']}")
        else:
            git_sh(f"git update-ref --no-deref HEAD {before['head']}")
        git_sh("git reset -q")
        done.append(f"{n or '?'} commit(s) taken off "
                    f"{(ref or 'HEAD').replace('refs/heads/', '')}"
                    f" ({tip[:7]}), index reset")
    if done:
        event("git_restored", detail=f"{role} changed the repository: "
                                     + "; ".join(done))
    return done


def git_commit(message: str, leave: tuple = ()) -> str:
    """Commit the whole tree (bar `leave`). Returns the new short SHA,
    or "" if nothing was committed.

    v8.1.2: the result used to be unchecked. `sh()` captures output and
    ignores the return code, so a commit that FAILED -- no git identity
    configured, a refusing pre-commit hook, a locked index -- left HEAD
    where it was and this function returned the PREVIOUS sha. The driver
    then marked the ticket [x], logged ticket_done with a stale sha and
    moved on, reporting a loop whose work never entered git at all.

    Third instance of the class the trial exit code belongs to: assuming
    an external process succeeded because nobody asked it.
    """
    before = sh("git rev-parse HEAD").stdout.strip()
    sh("git add -A" + (" -- . " + " ".join(
        shlex.quote(f":!{p}") for p in leave) if leave else ""))
    r = sh(f"git commit -m {shlex.quote(message)}")
    after = sh("git rev-parse HEAD").stdout.strip()
    if not after or after == before:
        why = (r.stderr.strip() or r.stdout.strip()
               or "nothing changed").splitlines()[-1]
        event("commit_failed", detail=why[:200])
        return ""
    return sh("git rev-parse --short HEAD").stdout.strip()


def flush_pregate(what: str) -> str:
    """Commit what the PLAN phase produced, the moment its gate clears.

    v8.1.7. The driver commits with `git add -A`, and nothing flushed
    between the Planner and the first ticket -- so the 2026-07-31 run's
    `feat(loop): Phase 1, Step 1 Environment Setup` also carried
    Plan.md, Evaluation.md, verdict.json, Architecture.md, the user's
    goal.json budget edit and the journal record: three authors in one
    commit titled after one ticket. That breaks governance.md section 1
    ("one domain per commit") and, worse, makes the Evaluator's
    per-ticket Boundary audit unpassable as stated -- it asserted "every
    file touched matches that ticket's declared Boundary" for a commit
    where goal.json and Architecture.md are in no Boundary at all
    (journal/retro-20260731-toy-816.md, problem 4).

    Called after each plan gate rather than before it, so the commit
    records the plan the human actually approved.
    """
    files = [ln[3:] for ln in
             sh("git status --porcelain -uall").stdout.splitlines()
             if ln[3:].strip()]
    if not files:
        return ""
    sha = git_commit(
        f"plan(loop): {what}\n\n"
        "Pre-gate artifacts, committed at the approval so the ticket\n"
        "commits that follow carry exactly one ticket each\n"
        "(governance.md section 1). Files:\n"
        + "\n".join(f"- {f}" for f in sorted(files)[:40])
        + ("\n- ..." if len(files) > 40 else ""))
    if sha:
        event("plan_committed", detail=f"{what} @ {sha}")
    return sha


def tree_fingerprint() -> str:
    """Hash of everything a session could have changed in this tree.

    v8.1.6. A Generator session that writes nothing cannot fix anything,
    and until now nothing noticed: the 2026-07-31 live run spent three
    consecutive sessions (84s, 74s, 80s) on one ticket that changed zero
    bytes, then escalated -- attempts 2 and 3 were decided before they
    were dispatched (journal/from-tmmluplus-eval-retro-20260731.md,
    problem 4).

    Tracked content comes from `git diff HEAD`; untracked files are
    fingerprinted by name+size+mtime rather than content, so a results
    parquet is not read on every dispatch. Metadata over-reports change
    (a rewrite with identical bytes looks like a change), and that is
    the safe direction: this function only ever decides whether to
    ESCALATE for NO change, so a false "changed" costs an attempt and a
    false "unchanged" would cost a wrong escalation.
    """
    h = hashlib.sha256()
    h.update(sh("git status --porcelain -uall").stdout.encode())
    h.update(sh("git diff HEAD").stdout.encode())
    for line in sh("git ls-files --others --exclude-standard"
                   ).stdout.splitlines():
        try:
            s = (ROOT / line).stat()
            h.update(f"{line}:{s.st_size}:{s.st_mtime_ns}".encode())
        except OSError:
            h.update(f"{line}:gone".encode())
    return h.hexdigest()


# 8.2.8: what an audit may leave behind. Everything else it changed in
# the tree is put back by restore_tree().
AUDIT_WRITES = ("Evaluation.md", "verdict.json")


def tree_snapshot() -> str:
    """Tree id of the working tree as the next `git add -A` commit would
    record it (gitignored files excluded), built in a throwaway index so
    the real one is untouched. "" when git cannot say -- the caller then
    restores nothing."""
    try:
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "GIT_INDEX_FILE": f"{d}/index"}
            for c in ("git read-tree HEAD", "git add -A"):
                if sh(c, env=env).returncode != 0:
                    return ""
            r = sh("git write-tree", env=env)
            tree = r.stdout.strip() if r.returncode == 0 else ""
            return tree if re.fullmatch(r"[0-9a-f]{40,64}", tree) else ""
    except Exception:
        return ""


def restore_tree(before: str, role: str) -> list:
    """Put back every file a read-only session changed, from the tree
    `before` was taken of; return the paths.

    8.2.8. The Evaluator's planted failure ("break the thing the
    criterion measures ... then restore") went into the working tree
    through a `python3 - <<EOF` heredoc, which the hook cannot read and
    lets through by design; its `cp` back was then denied, as it should
    be. The Generator's file stayed broken, the escalation's `wip(loop):`
    commit recorded the break, and the next audit did it again -- three
    audits of three in one toy run on 8.2.7 (2026-12-01), and once on
    8.2.2 (hook_corpus tr06). The prompt now says to plant in a copy;
    this is what holds when a session does not: the hook decides what a
    command may do, this decides what a session left behind."""
    if not before:
        return []
    after = tree_snapshot()
    if not after or after == before:
        return []
    restored = []
    diff = sh(f"git diff --name-status --no-renames -z {before} {after}")
    parts = diff.stdout.split("\0")
    for status, rel in zip(parts[0::2], parts[1::2]):
        # preview.7: nor the driver's own files. Before `start` writes
        # .gitignore (a `review-goal` round), events.jsonl and the traces
        # were in the tree, so the round's own session events were
        # "restored" away (twaiOcrV2 retro, problem 10; the preview.6
        # toy kept 5 events of two rounds).
        if not rel or rel in AUDIT_WRITES or rel.startswith("logs/") \
                or "/" + rel in DRIVER_IGNORED \
                or rel.startswith("journal/traces/"):
            continue
        dest = ROOT / rel
        if status == "A":
            dest.unlink(missing_ok=True)
        else:
            mode = sh(f"git ls-tree {before} -- {shlex.quote(rel)}"
                      ).stdout.split(" ")[0]
            blob = subprocess.run(["git", "cat-file", "blob",
                                   f"{before}:{rel}"], cwd=ROOT,
                                  capture_output=True)
            if blob.returncode != 0:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink() or dest.exists():
                dest.unlink()
            if mode == "120000":
                dest.symlink_to(blob.stdout.decode())
            else:
                dest.write_bytes(blob.stdout)
                dest.chmod(0o755 if mode == "100755" else 0o644)
        restored.append(rel)
    if restored:
        event("audit_restored",
              detail=f"{role} left {len(restored)} file(s) changed outside "
                     f"its authority; restored to the tree as it was "
                     f"before the session: " + ", ".join(restored[:10]))
    return restored


# governance.md section 5 declares these the driver's OWN ephemeral
# files, and declares them gitignored. Everything else the loop writes
# (Plan.md's [x], Evaluation.md, verdict.json, ledger.jsonl) is evidence
# a reviewer wants attached to the commit it explains, so it is left
# tracked on purpose.
DRIVER_IGNORED = ("/loop-state.json", "/loop-state.json.tmp",
                  "/goal-state.json", "/goal-state.json.tmp",
                  "/strategy.json",                   # 8.4.0-preview
                  "/goal-review.json",                 # preview.2
                  "/events.jsonl", "journal/traces/",
                  # 8.2.4: the machine verdict is the driver's to read
                  # and delete, never history. Tracked, its deletion
                  # before each Evaluator dispatch showed in `git diff
                  # HEAD`, and one audit read that as a Generator breach
                  # and escalated a ticket it had called correct (toy
                  # run on 8.2.2, 2026-11-10). The ledger row and the
                  # commit body already carry every verdict.
                  "/verdict.json",
                  # 8.1.21: the driver commits `git add -A`; opd-pipe
                  # cc4c156 carried five .pyc files the Evaluator had
                  # warned about one audit earlier.
                  "__pycache__/", "*.pyc",
                  # 8.2.5: seed_goal_files() SYMLINKS the venv, and git
                  # reads a symlink as a file, so `.venv/` -- the usual
                  # line -- does not match it and `git add -A` committed
                  # the link (journal/from-ifw-retro-20261201.md, L1c).
                  "/.venv", "/venv",
                  # preview.9: the owner's pages are rebuilt, not history.
                  "/views/",
                  "/pair-state.json",                  # preview.10
                  "/trials/",                          # preview.15
                  "/next.jsonl")                       # preview.12


def ensure_gitignore() -> None:
    """Keep the driver's own bookkeeping out of the feature commits.

    v8.1.5. `git_commit()` stages the whole tree deliberately -- it
    cannot know which of the Generator's files belong to the ticket --
    so .gitignore is the only place these can be excluded, and nothing
    was ensuring the entries existed. Toy run 4 (2026-07-30) put
    loop-state.json, events.jsonl and 1.2 MB of journal/traces into
    three `feat(loop):` commits, and its own final provenance audit is
    what caught it. run-logging.md section 1 already makes the Planner
    ensure `logs/` is ignored; these three had no owner.

    Fixed here rather than by narrowing `git add -A`, because the list
    is fixed and rule-bound (loop-protocol.md section 6) and because a
    project whose .gitignore says what governance.md says is correct
    for every tool that reads it -- `git status`, the user, the
    Evaluator -- not only for the driver's own commits.
    """
    gi = ROOT / ".gitignore"
    was = gi.read_text().splitlines() if gi.exists() else []
    # 8.2.2: the two root files are anchored. Unanchored, `events.jsonl`
    # also matched journal/raw/<record>/events.jsonl. A line an earlier
    # driver wrote is rewritten in place.
    have = ["/" + l.strip() if l.strip() in ("loop-state.json",
                                              "events.jsonl") else l
            for l in was]
    seen = {l.strip().rstrip("/") for l in have}
    missing = [p for p in DRIVER_IGNORED if p.rstrip("/") not in seen]
    if not missing:
        if have != was:
            gi.write_text("\n".join(have) + "\n")
            event("gitignore_updated", detail="anchored the driver's "
                                              "own patterns")
        return
    lines = have + ["", "# CDD loop driver, ephemeral (governance.md §5)"]
    gi.write_text("\n".join(lines + missing).lstrip("\n") + "\n")
    event("gitignore_updated", detail=", ".join(missing))


# 8.2.7: a refused `close` printed "LOOP NOT STARTED" over its reason
# (toy run on 8.2.6, journal/from-toy-826-20261201.md). main() names the
# command that refused; starting a loop keeps the old heading.
DIE_HEAD = "LOOP NOT STARTED"

FLAGS = {"--here", "--no-push", "--yes", "--force", "--timezone", "--tools",
         "--source", "--accept", "--new", "--clear", "--json", "--no-audit",
         "--change", "--run", "--usd", "--language", "--forbid-read",
         "--forbid-write", "--forbid-text", "--stall-min", "--min",
         "--main", "--noise", "--lower", "--files", "--as", "--try",
         "--explore", "--hours"}

USAGE = """python3 .claude/driver/loop.py <command>

the goal
  review-goal [--new] | review-goal --accept [G<n>] "<why>"
  start [--no-push] [--here]        detached driver, or resume
  stop                              `start` resumes
  status [--json]
  check                             the gates only
  approve | reject "<why>"          a human_gate
  next [--change | --run] [--usd=N] "<what>" | next --clear
  end-experiment "<why>"
  pause-after "Phase N, Step M"
  note "<what you changed and why>"
  signoff accept|caveats|reject "<your words>"

what you look at
  findings                          what is new since the last sign-off
  findings add known|ruled_out|open "<text>" [--source <record>]
  findings init                     an empty Findings.md
  view                              the owner's pages, now
  ruler                             how good the output is, every score
  ruler set --main=<key> --noise=<x> [--lower] [--files=a,b]
            -- <command with {out}>     it prints a JSON object of numbers
  ruler score [--as=simplest|ceiling] "<what>" <output directory>

a pair session
  pair start [--explore "<question>" --hours=N]
  pair run [--stall-min=N] -- <command>   the driver launches it, detached
  pair run --try "<what is different>" [--as=simplest] -- <command with {out}>
                                    the same, scored by the ruler
  pair wait [--min=N]               until it ends, at most 9 minutes a call
  pair kill
  pair end [--no-audit] "<what was decided, in the user's words>"

the project
  init [--yes] [--force] [--timezone Z] [--tools claude,cursor,agy]
       [--language "<name>"] [--forbid-read a,b] [--forbid-write a,b]
       [--forbid-text a,b]          "-" clears a key
  manifest                          maintainer: record this release

(bare)                              the driver in the foreground
Rules: .claude/rules/loop-protocol.md"""


LAST_DIE = [""]                  # 8.4.0-preview: why an experiment died


def die(msg: str) -> None:
    """Abort loudly. Never degrade to a partial loop silently."""
    LAST_DIE[0] = msg
    print(f"\n!! {DIE_HEAD}\n{msg}\n", file=sys.stderr)
    sys.exit(1)


# ---------- gate 1: machinery (is the loop actually installed?) -------

def require_cli() -> None:
    """The `claude` CLI must exist AND be logged in.

    v8.1.2: this was the loop's most load-bearing external part and the
    only one nothing checked. An unauthenticated CLI does not error --
    every session returns a normal JSON envelope whose result is "Not
    logged in", so the Planner writes no Plan.md, the Evaluator has
    nothing to review, and the loop escalates with "plan failed contract
    review twice". Observed 2026-07-30: four no-op sessions, $0 spent,
    and the actual diagnosis nowhere in the log.

    `claude auth status` is free, so this costs nothing. It dies only on
    a POSITIVE "not logged in" -- an unparseable answer (a future format
    change) must not block a working loop, because the sessions
    themselves remain the real gate.
    """
    problem = cli_problem()
    if problem:
        die(problem)


def cli_problem() -> str:
    """Why the `claude` CLI cannot run a session, or "". 8.3.1: split out
    of require_cli() so `init` can say it before any loop is started."""
    try:
        r = subprocess.run(["claude", "auth", "status"],
                           stdin=subprocess.DEVNULL, text=True,
                           capture_output=True, timeout=60)
    except FileNotFoundError:
        return ("The `claude` CLI is not on PATH. The driver spawns every "
                "phase through it.")
    except subprocess.TimeoutExpired:
        return ""                   # slow, not broken -- do not block
    try:
        auth = json.loads(re.search(r"\{.*\}", r.stdout, re.S).group(0))
    except (AttributeError, TypeError, json.JSONDecodeError):
        return ""                   # unreadable -- do not block
    if auth.get("loggedIn") is False:
        return ("The `claude` CLI is not logged in (`claude auth status` "
                "says loggedIn: false).\n"
                "  Every phase would return \"Not logged in\" and the loop "
                "would escalate with a\n"
                "  misleading reason. Run `claude auth login` first.")
    return ""


MANIFEST = ROOT / ".claude" / "driver" / "manifest.json"
# Template files a deployment copies verbatim. Excluded: per-deployment
# configuration (settings*.json, notify.sh), caches, the manifest, and
# the maintainer's toy scripts (preview.6: a toy deletes them, and must
# not then report itself as drifted).
TEMPLATE_SKIP = {".claude/settings.json", ".claude/settings.local.json",
                 ".claude/driver/notify.sh", ".claude/driver/manifest.json",
                 ".claude/cdd.json",                       # 8.3.0
                 ".claude/driver/toy_project.sh",
                 ".claude/driver/toy_experiment.sh"}


def framework_version() -> str:
    """The version in CLAUDE.md's title line, or "?"."""
    try:
        m = re.search(r"\(CDD\)\s+(\d+\.\d+(?:\.\d+)?(?:-[\w.]+)?)",
                      (ROOT / "CLAUDE.md").read_text())
        return m.group(1) if m else "?"
    except OSError:
        return "?"


def template_files() -> dict:
    """{repo-relative path: sha256} of every shipped template file."""
    out = {}
    paths = [ROOT / "CLAUDE.md"]
    for top in (".claude", "skills"):
        d = ROOT / top
        if d.is_dir():
            paths += [p for p in d.rglob("*") if p.is_file()]
    for p in paths:
        rel = p.relative_to(ROOT).as_posix()
        if rel in TEMPLATE_SKIP or "__pycache__" in rel \
                or rel.endswith(".pyc") or not p.exists():
            continue
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def write_manifest() -> Path:
    """Maintainer command (`loop.py manifest`): record what this release
    ships, so a deployment can tell whether its copy is the release."""
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    files = template_files()
    # Only what the release TRACKS. A file the CLI left under .claude/
    # (scheduled_tasks.lock, git-ignored) went into the 8.3.2-8.4.0
    # manifests, so every deployment of them reported
    # `+local(1: scheduled_tasks.lock)` for a file that is not the
    # framework's (found installing preview.2 into a fresh project).
    r = sh("git ls-files -- CLAUDE.md .claude skills")
    if r.returncode == 0 and r.stdout.strip():
        tracked = set(r.stdout.split())
        files = {k: v for k, v in files.items() if k in tracked}
    save(MANIFEST, {"version": framework_version(), "files": files})
    return MANIFEST


def template_drift():
    """(version, [changed or missing template files]) against the
    shipped manifest; None when no manifest is present.

    v8.1.20. Four deployments hot-patched the same three driver and hook
    defects and none of the eleven patches came home; each retro had to
    discover from prose that its `.claude/` was not the release it
    claimed (journal/retro-20261015-cross-project.md, section 4). The
    version a tree REPORTS is now `8.1.20+local(3: ...)` whenever its
    template files differ from the manifest, in `status`, in the
    journal's Outcome block and as a `template_drift` event at start --
    so "which framework ran this loop" has one honest answer and the
    patch that needs sending home has a name.
    """
    m = load(MANIFEST, None)
    if not isinstance(m, dict) or "files" not in m:
        return None
    here = template_files()
    changed = sorted(p for p, h in m["files"].items()
                     if here.get(p) != h)
    return str(m.get("version", "?")), changed


def framework_label() -> str:
    """`8.1.20`, or `8.1.20+local(2: a, b)` when template files differ
    from the shipped manifest."""
    d = template_drift()
    if d is None:
        return framework_version() + " (no manifest)"
    version, changed = d
    if not changed:
        return version
    names = ", ".join(Path(p).name for p in changed[:4]) \
        + (", …" if len(changed) > 4 else "")
    return f"{version}+local({len(changed)}: {names})"


def hook_selftest(via: str = "") -> str:
    """Run the hook once on a write every role is denied. "" when it
    denies (exit 2), else what happened.

    The project root it is given is a throwaway directory, so the denial
    it logs is not counted against any session of this loop.

    8.3.0: `via` runs it as that CLI calls it, and also checks the
    ALLOW answer: under Cursor's failClosed an allow that prints no JSON
    blocks every tool, which is a loop that cannot work, not a safe one.
    """
    hook = ROOT / ".claude" / "hooks" / "enforce_authority.py"
    with tempfile.TemporaryDirectory(prefix="cdd-hook-selftest-") as tmp:
        target = os.path.join(tmp, "goal.json")
        if via == "agy":
            calls = [{"toolCall": {"name": "write_file", "args": {
                          "Path": target, "Content": "x"}},
                      "workspacePaths": [tmp]},
                     {"toolCall": {"name": "view_file", "args": {
                          "AbsolutePath": target}},
                      "workspacePaths": [tmp]}]
        else:
            calls = [{"tool_name": "Write", "tool_input": {
                          "file_path": target}},
                     {"tool_name": "Shell" if via else "Bash",
                      "tool_input": {"command": "ls"}}]
        env = {**os.environ, "CDD_ROLE": "generator",
               "CDD_BOUNDARY": "src/", "CLAUDE_PROJECT_DIR": tmp}
        if via == "agy":
            env.pop("CLAUDE_PROJECT_DIR")
        runs = []
        for call in (calls if via else calls[:1]):
            try:
                runs.append(subprocess.run(
                    [sys.executable, str(hook)]
                    + (["--via", via] if via else []), cwd=tmp, text=True,
                    capture_output=True, timeout=30, input=json.dumps(call),
                    env=env))
            except (OSError, TimeoutExpired) as exc:
                return f"it could not be run: {exc}"
    deny, allow = runs[0], runs[-1]
    was = f" (as {via} calls it)" if via else ""
    if via == "agy":
        try:
            said = json.loads(deny.stdout).get("decision")
        except (ValueError, AttributeError):
            said = None
        if deny.returncode != 0 or said != "deny":
            return (f"exit {deny.returncode}, decision {said!r}, not "
                    f"'deny'{was}" + _tail(deny.stderr, 160))
    elif deny.returncode != 2:
        return f"exit {deny.returncode}, not 2{was}" + _tail(deny.stderr, 160)
    if via:
        try:
            ok = isinstance(json.loads(allow.stdout), dict) \
                and json.loads(allow.stdout).get("decision") != "deny"
        except ValueError:
            ok = False
        if allow.returncode != 0 or not ok:
            return (f"a read was not allowed with a JSON answer{was}: exit "
                    f"{allow.returncode}, stdout {allow.stdout.strip()!r}"
                    + _tail(allow.stderr, 160))
    return ""


# 8.3.0: how each other CLI is told to call the hook. `loop.py init`
# writes these; machinery() refuses a loop whose roles use a CLI that is
# not wired this way. Cursor runs a project hook from the project root;
# agy from the directory holding hooks.json.
HOOK_WIRING = {
    "cursor": (".cursor/hooks.json", {"version": 1, "hooks": {"preToolUse": [
        {"command": "python3 .claude/hooks/enforce_authority.py --via cursor",
         "failClosed": True}]}}),
    "agy": (".agents/hooks.json", {"cdd-authority": {"PreToolUse": [
        {"matcher": "*", "hooks": [
            {"command": "python3 ../.claude/hooks/enforce_authority.py "
                        "--via agy"}]}]}}),
}


def wiring_problem(backend: str) -> str:
    """Why `backend`'s sessions would run without the authority hook,
    or "". Measured (cli_contract.sh): Cursor ignores Claude's
    `onFailure`, so only its own file with `failClosed` blocks on a hook
    that crashes; either CLI skips a hooks file that does not parse --
    silently, with every tool allowed."""
    rel, _ = HOOK_WIRING[backend]
    path = ROOT / rel
    try:
        d = json.loads(path.read_text())
    except OSError:
        return f"{rel} is missing"
    except ValueError as exc:
        return f"{rel} does not parse ({exc}) -- the CLI would skip it"
    if backend == "cursor":
        ok = [h for h in ((d.get("hooks") or {}).get("preToolUse") or [])
              if isinstance(h, dict) and "enforce_authority.py --via cursor"
              in str(h.get("command", ""))]
        if not ok:
            return f"{rel} has no preToolUse entry for the hook"
        if not all(h.get("failClosed") is True for h in ok):
            return f'{rel}: the hook entry needs "failClosed": true'
        return ""
    for name, spec in (d.items() if isinstance(d, dict) else []):
        if not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        for grp in spec.get("PreToolUse") or []:
            if isinstance(grp, dict) and grp.get("matcher") in ("*", "") \
                    and any("enforce_authority.py --via agy"
                            in str(h.get("command", ""))
                            for h in grp.get("hooks") or []):
                return ""
    return f'{rel} has no enabled PreToolUse group (matcher "*") for the hook'


def require_backend(backend: str) -> None:
    """The other CLI is installed and, where it can say, logged in."""
    problem = backend_problem(backend)
    if problem:
        die(problem)


def backend_problem(backend: str) -> str:
    """Why `backend`'s CLI cannot run a session, or "" (8.3.1: `init`
    asks too)."""
    exe = BACKENDS[backend][0]
    if not shutil.which(exe):
        return f"A role runs on {backend}, and `{exe}` is not on PATH."
    if backend == "cursor":
        try:
            r = subprocess.run([exe, "status"], stdin=subprocess.DEVNULL,
                               text=True, capture_output=True, timeout=60)
        except (OSError, TimeoutExpired):
            return ""                   # slow or odd -- do not block
        if re.search(r"not (logged|authenticated)", r.stdout + r.stderr,
                     re.I):
            return f"`{exe}` is not logged in. Run `{exe} login` first."
    return ""


def forbid_read_gap() -> str:
    """Why a `forbid_read` would not hold against Read and Grep, or ""."""
    if not forbid_list("forbid_read"):
        return ""
    matchers = [grp.get("matcher", "") for grp in (
        (load(SETTINGS, {}) or {}).get("hooks", {}).get("PreToolUse") or [])
        if any("enforce_authority.py" in str(h.get("command", ""))
               for h in grp.get("hooks") or [])]

    def reaches(tool):
        return any(m in ("", "*") or re.fullmatch(m, tool)
                   for m in matchers if isinstance(m, str))
    missing = [t for t in ("Read", "Grep") if not reaches(t)]
    if not missing:
        return ""
    return (f"Goal.md or .claude/cdd.json has forbid_read, and "
            f"{', '.join(missing)} never reach the hook: the PreToolUse "
            f"matcher in .claude/settings.json must include them, e.g.\n  "
            f'"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit|Read|'
            f'Grep|NotebookRead"')


def machinery() -> None:
    """Layer-A preflight: the loop's own parts.

    Motivated by journal/from-ccd-ai-bench-retro-20260715.md -- a project
    deployed with the v8.0 CLAUDE.md but no .claude/driver silently
    degraded to a manual 7.0 flow and reported itself as 8.0. A missing
    part must abort, never degrade.
    """
    required = [AGENTS / f"cdd-{r}.md" for r in ROLES] + [
        ROOT / ".claude" / "hooks" / "enforce_authority.py",
        ROOT / ".claude" / "rules" / "loop-protocol.md"]
    missing = [str(f.relative_to(ROOT)) for f in required
               if not f.exists()]
    if missing:
        # v8.1.10: pointed at `v8.0-draft/INSTALL.md`, a path that has
        # never existed in a released tree -- so the one message a
        # half-deployed project ever sees named a file it could not open.
        die("Loop machinery is incomplete -- re-copy CLAUDE.md, .claude/ "
            "and skills/ from the\n"
            "  framework repo (README `Setup`, or MAINTENANCE.md "
            "`Upgrading a Deployed Project`).\n"
            "  missing: " + ", ".join(missing))

    # 8.3.0: the project's own defaults parse, or nothing starts
    bad = project_cfg_problems()
    if bad:
        die(".claude/cdd.json is not usable:\n  - " + "\n  - ".join(bad))
    in_use = backends_in_use(experiment_cfg())
    if "claude" in in_use:
        require_cli()
    for backend in in_use:
        if backend == "claude":
            continue
        require_backend(backend)
        why = wiring_problem(backend) or hook_selftest(backend)
        if why:
            rel, spec = HOOK_WIRING[backend]
            die(f"A role runs on {backend}, and its authority hook is not "
                f"working: {why}.\n  Run `python3 .claude/driver/loop.py "
                f"init --tools {backend}`, or put this in {rel} and "
                f"commit it:\n  " + json.dumps(spec))

    if "enforce_authority.py" not in json.dumps(load(SETTINGS, {})):
        die("The PreToolUse hook is not wired in .claude/settings.json.\n"
            "  Without it, phase authority is prose, not enforcement --\n"
            "  every guarantee in .claude/rules/phase-authority.md is\n"
            "  honour-system only. Wire it before running unattended.")
    # v8.1.8: a deployment is CLAUDE.md + .claude/ + skills/. The first
    # two are load-bearing and abort above; `skills/` does NOT, because
    # cdd-planner.md has a documented fallback (plan from Goal.md +
    # task-ticket-format.md, and say so) that a project may legitimately
    # rely on. But the fallback should be a CHOICE, not a silent
    # discovery -- the toy ran four loops on it before anyone noticed
    # (journal/retro-20260731-toy-816.md, problem 5).
    # 8.2.2: wired is not working. A PreToolUse hook that crashes,
    # times out or is missing is ALLOWED by the CLI unless its entry
    # says `"onFailure": "block"` (cli_contract.sh), and this gate only
    # ever looked for the hook's file name in settings.json.
    entries = [h for grp in (load(SETTINGS, {}).get("hooks", {})
                             .get("PreToolUse") or [])
               for h in (grp.get("hooks") or [])
               if "enforce_authority.py" in str(h.get("command", ""))]
    if any(h.get("onFailure") != "block" for h in entries):
        die('The PreToolUse hook is wired to fail OPEN. Add\n'
            '  "onFailure": "block"\n'
            "  to its entry in .claude/settings.json: without it a hook "
            "that crashes or\n  times out lets the tool call through.")
    # preview.2, found by the first live goal review: the shipped matcher
    # was Bash|Write|Edit|..., so Read and Grep never reached the hook and
    # a goal's forbid_read held only against the shell. settings.json is
    # the deployment's own file (TEMPLATE_SKIP), so an upgraded project
    # keeps the old matcher: say so before a goal that relies on it runs.
    if forbid_read_gap():
        die(forbid_read_gap())
    broken, absent = forbid_tried()                         # preview.15
    if broken:
        die("The forbid lists, tried on the hook: " + "; ".join(broken)
            + ". Write one plain path per entry, inside the project or "
              "absolute outside it.")
    if absent:
        event("forbid_names_nothing", detail="; ".join(absent)
              + " -- nothing is at that path now: check the spelling")
    why = hook_selftest()
    if why:
        die("The PreToolUse hook did not deny a write it must deny "
            f"({why}).\n  Phase authority is not being enforced; "
            "nothing was started.")
    thin = [p for p in ("skills", "CLAUDE.md") if not (ROOT / p).exists()]
    if thin:
        event("deployment_thin", detail=(
            "no " + " and no ".join(thin) + " in this tree -- the "
            "Planner will fall back to task-ticket-format.md and mode "
            "skills will not shape the tickets"))
    event("machinery_ok", detail=f"{len(ROLES)} agents + hook wired")
    drift = template_drift()
    if drift and drift[1]:
        # v8.1.20: visible, not fatal -- a hot-patch under a live loop is
        # the documented emergency; the sin is that it stays silent.
        event("template_drift", detail=(
            f"framework {framework_label()} -- these template files differ "
            f"from the shipped {drift[0]} manifest: {', '.join(drift[1])}. "
            f"Send the patch home: git format-patch -1 <sha> -o "
            f"<framework-repo>/journal/hotfixes/ (MAINTENANCE.md)"))


# ---------- gate 2: goal contract is well-formed ----------------------

def is_recorder(c: dict) -> bool:
    """`metric >= 0`: present and numeric, the loop never stops on it."""
    return c.get("op") == ">=" and is_number(c.get("value")) \
        and c["value"] == 0


def probe_problems(c: dict, where: str) -> list:
    """A bar the loop stops on names where its number came from.

    8.2.4. The rule has been prose in the Ask phase since 8.1.20, and it
    is still the largest single cause of replans three retros later: 7
    of 10 loops in one deployment amended or converted a bar, and 10 of
    its 19 replans were a pre-registered bar meeting reality
    (journal/from-taujudgeexp-retro-20261110.md, problem 1; six of seven
    deployments before it, journal/retro-20261015-cross-project.md, S2).
    The contract review's Earnable? check caught most of them -- after a
    Planner session had been bought. This is the same check, moved to
    where nothing has been spent. The driver cannot judge what a probe
    SAYS; that stays with the review, which now has a line to read for
    every bar.
    """
    if is_recorder(c):
        return []
    probe = c.get("probe")
    if isinstance(probe, str) and probe.strip():
        return []
    return [f"{where}: `{c.get('metric')} {c.get('op')} {c.get('value')}` "
            f"is a bar the loop stops on, and it has no `probe`. Quote "
            f"the command that was run and what it printed (`\"probe\": "
            f"\"<command> -> <output>\"`), or `by construction: <why>` "
            f"for a number the Spec fixes. With neither, report it: name "
            f"it under the `{{\"reports\": [...], \"source\": ...}}` "
            f"criterion and keep the bar in the report -- beside one "
            f"criterion that reads red when nothing ran."]


def validate_goal(cfg: dict) -> None:
    """Die on an unusable experiment contract (used by `check`)."""
    problems = contract_problems(cfg)
    if problems:
        die("Experiment.md's Contract is not usable:\n  - "
            + "\n  - ".join(problems))


def contract_problems(cfg: dict) -> list:
    """A loop with no machine-checkable criteria cannot know it is done.

    8.4.0-preview: this is the EXPERIMENT contract (Experiment.md's
    Contract block, written by the Strategist and audited by the
    Evaluator's contract review). The driver only checks that it is
    well-formed -- never what it means. Returned, not fatal: a bad
    contract goes back to the Strategist.
    """
    problems = []
    crit = cfg.get("criteria")
    if crit == [] and unit_kind(cfg) == "change":           # preview.13
        pass        # done is its tickets and the closing audit of the diff
    elif not isinstance(crit, list) or not crit:
        problems.append("criteria: must be a non-empty list -- a loop "
                        "without criteria can only guess when it is done")
    else:
        for i, c in enumerate(crit):
            where = f"criteria[{i}]"
            if not isinstance(c, dict):
                problems.append(f"{where}: must be an object")
                continue
            for k in ("metric", "op", "value", "source"):
                if k not in c:
                    problems.append(f"{where}: missing '{k}'")
            if c.get("op") not in OPS:
                problems.append(f"{where}: op {c.get('op')!r} not in "
                                f"{sorted(OPS)}")
            if "source" in c and inside_project(c["source"]) is None:
                problems.append(f"{where}: source {c['source']!r} must be "
                                f"a path inside the project")
            if all(k in c for k in ("metric", "op", "value")):
                problems += probe_problems(c, where)
            problems += reports_problem(c, where)
    problems += score_problems(cfg)                         # preview.16
    budgets = cfg.get("budgets")
    if not budgets or not isinstance(budgets, dict):
        problems.append("budgets: missing -- caps are circuit breakers, "
                        "not optional. Set them before running "
                        "unattended.")
    else:
        # 8.2.2: any non-empty dict passed, and an absent `max_usd` is
        # read as 1e9 -- a loop with no spend cap cleared this gate.
        if "max_usd" not in budgets:
            problems.append("budgets.max_usd: missing -- the spend cap "
                            "is the one cap with no safe default")
        for k, v in budgets.items():
            if not is_number(v):
                problems.append(f"budgets.{k}: {v!r} is not a number")
    grace = (cfg.get("monitor") or {}).get("kill_grace_s") \
        if isinstance(cfg.get("monitor"), dict) else None
    if grace is not None and not (is_number(grace) and grace >= 0):
        problems.append(f"monitor.kill_grace_s: {grace!r} -- seconds "
                        f"between SIGTERM and SIGKILL, a number >= 0 "
                        f"(default {KILL_GRACE_SECONDS})")
    if cfg.get("type") not in GOAL_TYPES:
        problems.append(f"type: {cfg.get('type')!r} -- the Planner loads "
                        f"its mode skill by goal type; one of "
                        f"{', '.join(GOAL_TYPES)}")
    for c in cfg.get("preflight", []):
        if not isinstance(c, dict) or "run" not in c or "name" not in c:
            problems.append(f"preflight entry needs 'name' and 'run': {c}")
        elif c.get("when", "always") not in ("always", "first-start"):
            problems.append(f"preflight '{c['name']}': when must be "
                            f"'always' (default) or 'first-start', not "
                            f"{c.get('when')!r}")
    # v8.1.16: every role names its model, in full, in the contract. The
    # Ask phase asks the user; the driver refuses a missing role or a
    # tier alias, so "which model ran this loop" is always answerable
    # from goal.json rather than from what the CLI resolved that day.
    models = cfg.get("models")
    if not isinstance(models, dict):
        problems.append("models: missing -- name a full model ID per role "
                        f"({', '.join(ROLES)}), e.g. "
                        + json.dumps(DEFAULT_MODELS))
    else:
        for role in list(ROLES) + [t for t in MODEL_TIERS if t in models]:
            why = model_problem(models.get(role))
            if why:
                problems.append(f"models.{role}: {why} (e.g. "
                                f"{DEFAULT_MODELS[role.split('_')[0]]!r})")
        # 8.3.0: a CLI that reports no cost leaves `max_usd` blind to
        # its sessions, so the loop must be bounded by a count instead.
        blind = [b for b in backends_in_use(cfg) if b not in METERED]
        b = cfg.get("budgets") if isinstance(cfg.get("budgets"), dict) \
            else {}
        if blind and "max_iterations" not in b and "max_iterations" \
                not in (project_cfg().get("budgets") or {}):
            problems.append(
                f"budgets.max_iterations: required when a role runs on "
                f"{', '.join(blind)} -- that CLI reports no cost, so "
                f"max_usd cannot see those sessions")
    effort = cfg.get("effort", {})
    if not isinstance(effort, dict):
        problems.append("effort: must be an object, one level per role, "
                        f"e.g. {json.dumps(DEFAULT_EFFORT)}")
    else:
        for role, lvl in effort.items():
            if (role not in ROLES and role not in MODEL_TIERS) \
                    or lvl not in EFFORT_LEVELS:
                problems.append(
                    f"effort.{role}: {lvl!r} -- roles are {ROLES} "
                    f"(tiers {MODEL_TIERS}), "
                    f"levels are {EFFORT_LEVELS}")
    return problems


GOAL_BUDGET_KEYS = ("max_usd", "max_experiments")
DIRECTION_HEADING = "## From the direction to this experiment"


def goal_problems(g: dict) -> list:
    """Goal.md's Contract: the human's frozen goal (8.4.0-preview).

    budgets.max_usd and budgets.max_experiments bound the whole chain of
    experiments; `reached` (optional) is a list of criteria the driver
    checks after every experiment; `models` names every role.
    """
    out = []
    if not str(g.get("goal", "")).strip():
        out.append("goal: a one-line title of what you want")
    b = g.get("budgets")
    if not isinstance(b, dict):
        out.append("budgets: missing -- max_usd and max_experiments bound "
                   "the whole goal")
    else:
        for k in GOAL_BUDGET_KEYS:
            if not is_number(b.get(k)) or b.get(k) <= 0:
                out.append(f"budgets.{k}: required, a number > 0")
        for k, v in b.items():
            if not is_number(v):
                out.append(f"budgets.{k}: {v!r} is not a number")
    reached = g.get("reached", [])
    if not isinstance(reached, list):
        out.append("reached: a list of criteria, or leave it out")
    else:
        for i, c in enumerate(reached):
            if not isinstance(c, dict) or any(
                    k not in c for k in ("metric", "op", "value", "source")) \
                    or c.get("op") not in OPS \
                    or inside_project(c.get("source", "")) is None:
                out.append(f"reached[{i}]: needs metric, op ({sorted(OPS)}), "
                           f"value and a source inside the project")
            elif isinstance(c, dict):
                out += reports_problem(c, f"reached[{i}]")
    for k in ("forbid_read", "forbid_text", "forbid_write"):  # preview.2
        v = g.get(k, [])
        if not isinstance(v, list) or not all(
                isinstance(x, str) and x.strip() for x in v):
            out.append(f"{k}: a list of non-empty strings, or leave it out")
    if g.get("human_gate") not in (None, "first-plan"):
        out.append('human_gate: "first-plan", or leave it out')
    v = g.get("human_display", [])                          # preview.7
    if not isinstance(v, list) or not all(
            isinstance(x, str) and x.strip() for x in v):
        out.append("human_display: a list of what the screen must show, "
                   "or leave it out")
    models = g.get("models")
    if not isinstance(models, dict):
        out.append("models: name a full model ID per role "
                   f"({', '.join(ROLES)}), e.g. " + json.dumps(DEFAULT_MODELS))
    else:
        for role in list(ROLES) + [t for t in MODEL_TIERS if t in models]:
            why = model_problem(models.get(role))
            if why:
                out.append(f"models.{role}: {why}")
        if panel_problem(models):                           # preview.3
            out.append(panel_problem(models))
    return out


def goal_constraints() -> str:
    """Goal.md's `## Constraints` section, for every Generator dispatch.

    8.4.0-preview, found by the T2 toy: a Generator handed one ticket
    never saw the goal's "decide from runs, never read the harness's
    source", printed the source, and its whole experiment ended on the
    breach. A constraint the user set binds every session, so every
    session that acts is told it.
    """
    try:
        text = GOAL_MD.read_text()
    except OSError:
        return ""
    m = re.search(r"^## Constraints[ \t]*\n(.*?)(?=^## |\Z)", text,
                  re.M | re.S)
    body = m.group(1).strip() if m else ""
    return ("\n\nThe goal's constraints (Goal.md, set by the user -- they "
            "bind you as much as the ticket does):\n" + body) if body else ""


def experiment_problems(text: str, cfg: dict, f: dict) -> list:
    """What ties an experiment to the north star (8.4.0-preview, A3):
    the prose section, the 未知 it answers, the findings it builds on."""
    out = []
    m = re.search(r"^" + re.escape(DIRECTION_HEADING) + r"[ \t]*\n(.*?)(?=^## |\Z)",
                  text, re.M | re.S)
    if not m or len(m.group(1).strip()) < 40:
        out.append(f"Experiment.md needs a `{DIRECTION_HEADING}` section: "
                   f"the direction in your own words, what this experiment "
                   f"answers, and what each outcome would mean")
    live = {i for sec in ("known", "ruled_out", "open")
            for i, _ in f.get(sec, [])}
    ans = cfg.get("answers")
    if ans == "new":
        if not str(cfg.get("question", "")).strip():
            out.append('answers "new" needs a "question": the unknown this '
                       'experiment adds to Findings and answers')
    elif ans not in {i for i, _ in f.get("open", [])}:
        out.append(f"answers: {ans!r} is not an Open entry of Findings.md "
                   f"(name one, or \"new\" with a \"question\")")
    built = cfg.get("builds_on", [])
    if not isinstance(built, list):
        out.append("builds_on: a list of Findings ids")
    else:
        gone = [i for i in built if i not in live]
        if gone:
            out.append(f"builds_on: {', '.join(map(str, gone))} not in "
                       f"Findings.md (or moved to History)")
    return out + criteria_shape_problems(cfg)


def criteria_shape_problems(cfg: dict) -> list:
    """Recorders alone cannot read red, and an experiment holds so many
    bars. Shared by the Strategist's contract and (preview.13) the
    Contract block a Planner writes for the owner's change or run."""
    out = []
    # preview.8: recorders alone cannot read red. The 847 toys: a build's
    # `>= 0` let a broken suite read done (two REVISEs, then the end), a
    # sweep's let an empty summary read done.
    crit = [c for c in cfg.get("criteria") or [] if isinstance(c, dict)]
    if crit and all(is_recorder(c) or "reports" in c for c in crit):
        out.append("every criterion only reports a value, so an empty "
                   "or broken run reads green: add one that reads red when "
                   "nothing ran (what ran `>= 1`, `\"probe\": \"by "
                   "construction: nothing ran writes 0\"`) -- or, for a "
                   "build or modify, the bar that defines done")
    bars = [c for c in crit if "reports" not in c]
    cap = size_limit("max_criteria", MAX_CRITERIA)
    if len(bars) > cap:                                     # preview.12
        out.append(
            f"{len(bars)} criteria, and an experiment holds at most {cap:g}"
            f": keep the bars it stops on, and name every value it only "
            f"reports under ONE criterion, `{{\"reports\": [\"<name>\", "
            f"...], \"source\": \"<file>\"}}` (green when the file holds "
            f"a value for each) -- or this is two experiments")
    return out


def goal_size_problems(g: dict) -> list:
    """A goal's `reached` holds what the user will hold at the end and
    how they judge it (preview.12): twaiOcrV2's had 72 lines, most of
    them HOW the pipeline should work. Checked when a goal is reviewed
    and first started, never on one already running."""
    bars = [c for c in g.get("reached") or []
            if isinstance(c, dict) and "reports" not in c]
    cap = size_limit("max_reached", MAX_REACHED)
    if len(bars) <= cap:
        return []
    return [f"`reached` has {len(bars)} bars, and a goal holds at most "
            f"{cap:g}: what the system must DO is a `decided` row of "
            f"Design.md, a value you only want reported goes under one "
            f"`{{\"reports\": [...], \"source\": ...}}` criterion, and "
            f"`reached` keeps what you will hold at the end"]


# ---------- what a goal moves, and the ruler (preview.15) ---------------
#
# journal/retro-20261217-twaiocrv2.md, problem 1: in six goals no one was
# asked which number a goal was for, and 154 of 155 bars did not say how
# good the output was. The four answers below are each checked against
# something written down; the last one costs a sentence of the user's.

MOVES = ("metric", "deliverable", "ruler", "none")
MOVES_HOW = (
    '"moves" holds one of: {"metric": "<a `reached` number the ruler '
    'prints>", "from": <what the scoreboard reads now>[, "why": "<the '
    'user\'s sentence, when a row is there already>"]} | {"deliverable": '
    '"<words quoted from Concept.md>"} | {"ruler": "<what it will '
    'measure>"} (a project\'s first goal) | {"none": "<the user\'s own '
    'sentence: why this goal moves no number>"}')


def ruler_cfg() -> dict:
    """The project's ruler, or {} when it has none that is usable."""
    r = project_cfg().get("ruler")
    return r if r is not None and not ruler.problems(r) else {}


def goal_moves(g: dict) -> tuple:
    """(kind, its words), or ("", "")."""
    m = g.get("moves")
    kinds = [k for k in MOVES if k in m] if isinstance(m, dict) else []
    return (kinds[0], str(m[kinds[0]]).strip()) if len(kinds) == 1 \
        else ("", "")


def moves_problems(g: dict) -> list:
    """Why this goal does not say what it moves; [] when it does. Asked
    when a goal is reviewed and first started, never of one running."""
    kind, text = goal_moves(g)
    if not kind:
        return ["moves: a goal says which number it moves, or what it "
                "delivers. " + MOVES_HOW]
    if kind in ("ruler", "none"):
        return [] if len("".join(text.split())) >= 6 else [
            f"moves.{kind}: one whole sentence. " + MOVES_HOW]
    if kind == "deliverable":
        try:
            concept = (ROOT / "Concept.md").read_text(errors="ignore")
        except OSError:
            concept = ""
        want = "".join(text.split())
        return [] if len(want) >= 2 and want in "".join(concept.split()) \
            else [f"moves.deliverable: Concept.md does not say `{text}`. "
                  f"Quote the words that name it, or change Concept.md in "
                  f"[discuss]"]
    r, was = ruler_cfg(), g["moves"].get("from")
    if not r:
        return [f"moves.metric: the project has no ruler, so nothing says "
                f"where `{text}` stands. Its first goal builds one and "
                f"scores the simplest way with it. " + MOVES_HOW]
    if not any(isinstance(c, dict) and c.get("metric") == text
               for c in g.get("reached") or []):
        return [f"moves.metric: `{text}` is not one of `reached`"]
    b = ruler.board(r, ROOT)
    if not b["simplest"]:
        return ["moves.metric: the scoreboard holds no simplest way to "
                "compare with: `loop.py ruler score --as=simplest "
                '"<what it is>" <its output directory>`']
    seen = [x["scores"][text] for x in b["rows"]
            if text in (x.get("scores") or {})]
    near = r["noise"] if text == r["main"] else 0
    if not seen:
        return [f"moves.metric: the ruler prints no `{text}` (it prints "
                f"{', '.join(b['simplest'].get('scores') or {})})"]
    if not is_number(was) or not any(
            abs(v - was) <= near + 0.01 * abs(v) for v in seen):
        return [f"moves.from: {was!r} is not a number the scoreboard holds "
                f"for `{text}` (it holds "
                + ", ".join(f"{v:.4g}" for v in seen[-8:]) + ")"]
    there = already_there(g)                                # preview.16
    return [f"moves.why: the scoreboard already holds what this goal wants: "
            f"{ruler.line(there, r)}. What does the goal add -- the same "
            f"number on data no trial saw, or another way the user keeps "
            f"for a reason of their own? Their sentence goes in moves.why; "
            f"if that row is simply to become the system, it is a change, "
            f"not a goal"] if there else []


def already_there(g: dict, gs: dict = None) -> dict:
    """The scoreboard's best row, when it meets the bar this goal sets on
    its number, no experiment of the goal made it, and Goal.md does not
    say why another way is wanted; else {}.

    preview.16: with one way at 1.0 and the decided design at 0.15, the
    Strategist of a toy planned the repair of the design, and said it had
    weighed asking. One project did that for five goals.
    """
    kind, text = goal_moves(g)
    r = ruler_cfg()
    if kind != "metric" or not r or text != r["main"] \
            or len("".join(str(g["moves"].get("why") or "").split())) >= 6:
        return {}
    best = ruler.board(r, ROOT)["best"]
    mine = {Path(e["record"]).stem for e in (gs or {}).get("experiments")
            or [] if e.get("record")}
    bars = [c for c in g.get("reached") or []
            if isinstance(c, dict) and c.get("metric") == text
            and c.get("op") in OPS and is_number(c.get("value"))]
    return best if best and bars and best.get("by") not in mine and all(
        OPS[c["op"]](best["value"], c["value"]) for c in bars) else {}


def moves_line(g: dict) -> str:
    """What this goal moves and where that stands, read off the disk;
    "" for a goal written before preview.15."""
    kind, text = goal_moves(g)
    if kind != "metric":
        return {"": "", "deliverable": "delivers: ", "ruler": "builds the "
                "ruler: ", "none": "moves no number: "}[kind] + text
    c = next((c for c in goal_criteria(g)
              if isinstance(c, dict) and c.get("metric") == text), None)
    r = check_criteria({"criteria": [c]})[1][0] if c else {}
    now_ = r.get("actual")
    why = " ".join(str(g["moves"].get("why") or "").split())
    return (f"{text}: {g['moves'].get('from')} when the goal began -> "
            f"{c['op'] if c else '?'} {c['value'] if c else '?'} wanted; "
            + (f"{now_} now ({r['source']})" if is_number(now_)
               else "no finished experiment holds it yet")
            + (f". Why, when a row had it already: {why}" if why else ""))


def ruler_line() -> str:
    """The project's number on one line, or what is missing."""
    r = ruler_cfg()
    return ruler.summary(r, ROOT) if r else (
        "no ruler yet: nothing says how good the output is")


def ruler_note() -> str:
    """What the Strategist is told of it."""
    r = ruler_cfg()
    if not r:
        return ""
    return (f"\n\nThe project's ruler: `{r['command']}` -- {ruler_line()} "
            f"({ruler.SCORES} holds every row). An experiment that "
            f"produces output names that directory in its contract as "
            f"`\"score\": \"results/<experiment>/out\"`: the driver runs the "
            f"ruler on it and writes the numbers to `results/<experiment>/"
            f"out.json`, which a criterion may read. Its outcomes say how "
            f"that compares with the simplest way. A way SIMPLER than the "
            f"design may be measured at any time; a `decided` row binds "
            f"what is built, not what is measured. One that beats the "
            f"design past the noise is a `redirect` with both rows, "
            f"unless Goal.md already chose between them.")


def rival_note(g: dict, gs: dict) -> str:
    """What the Strategist is told when a row of the scoreboard has done
    what the goal wants and Goal.md does not say why that is not it."""
    there = already_there(g, gs)
    return (f"\n\n!! The scoreboard already holds what this goal wants, by "
            f"another way than yours: {ruler.line(there, ruler_cfg())} "
            f"(`{str(there.get('command') or there.get('out'))[:200]}`). "
            f"Goal.md gives no reason to want a different one. Spending the "
            f"goal on bringing another way up to it is the user's choice, "
            f"not yours: write the `redirect` that asks which of the two "
            f"becomes the system, with both numbers.") if there else ""


# preview.16 (journal/retro-20261217-twaiocrv2.md, problem 5): 66 % of one
# project's code sat in packages named after experiments, half of it
# summaries, aggregates and checks, and four of its last eight replans
# were defects of that bookkeeping; none was about a model's output. An
# experiment names the directory it fills; the driver scores it, writes
# the numbers and books the row.

def score_file(cfg: dict) -> str:
    """Where the driver writes the numbers of an experiment's `score`
    directory: beside it, as `<directory>.json`. "" without one."""
    d = cfg.get("score")
    return f"{d.strip().rstrip('/')}.json" \
        if isinstance(d, str) and d.strip().rstrip("/") else ""


def score_problems(cfg: dict) -> list:
    """What is wrong with a contract's `score`, and with a criterion that
    reads its numbers."""
    if cfg.get("score") is None:
        return []
    f, r = score_file(cfg), ruler_cfg()
    d = inside_project(f[:-5]) if f else None
    if d is None or d == Path(os.path.abspath(ROOT)):
        return ["score: the output directory the ruler scores, a path "
                "inside the project only this experiment writes"]
    if not r:
        return ["score: this project has no ruler, so there is nothing to "
                "score it with: leave it out"]
    known = set((ruler.board(r, ROOT)["simplest"] or {}).get("scores") or {})
    asked = {x for c in cfg.get("criteria") or []
             if isinstance(c, dict) and c.get("source") == f
             for x in (c["reports"] if isinstance(c.get("reports"), list)
                       else [c.get("metric")])}
    odd = sorted(str(x) for x in asked - known) if known else []
    return [f"criteria read {', '.join(odd)} from {f}, and the ruler "
            f"prints only {', '.join(sorted(known))}"] if odd else []


def score_note(cfg: dict) -> str:
    """What a Planner and a reviewer are told of `score`."""
    f = score_file(cfg)
    return (f"\n`score` in the contract is the driver's: it runs the "
            f"project's ruler on `{f[:-5]}/` after each ticket that changes "
            f"it and writes the numbers to `{f}`. NO ticket writes or owns "
            f"`{f}`, and none needs a summary script for them; the ticket "
            f"that fills the directory smoke-tests the ruler on one item "
            f"first.\n") if f else ""


def tree_stamp(d: Path) -> str:
    """The files under `d`, by name, size and time; "" for none."""
    h, n = hashlib.sha256(), 0
    for p in sorted(x for x in d.rglob("*") if x.is_file()):
        s, n = p.stat(), n + 1
        h.update(f"{p.relative_to(d)}\0{s.st_size}\0{s.st_mtime_ns}\n"
                 .encode())
    return h.hexdigest()[:16] if n else ""


def score_experiment(cfg: dict, st: dict) -> bool:
    """Run the ruler on the contract's `score` directory when a ticket
    has changed it, and write the numbers beside it; True when it ran.
    The numbers are the driver's own: the file is written from the
    driver's copy each time the criteria are read, whatever a session
    left there."""
    f, r = score_file(cfg), ruler_cfg()
    d = inside_project(f[:-5]) if f else None
    files = tree_stamp(d) if r and d and d.is_dir() else ""
    if not files:
        return False
    k = ruler.key(r, ROOT)
    had = st.get("score") or {}
    fresh = had.get("stamp") != f"{k} {files}"
    if fresh:
        nums, why = ruler.run(r, f[:-5], ROOT)
        had = st["score"] = {"stamp": f"{k} {files}", "ruler": k,
                             "out": f[:-5], "nums": nums, "why": why}
        event("scored", detail=f"{f[:-5]}: " + (why or ", ".join(
            f"{a} {b:.4g}" for a, b in nums.items())))
    save(ROOT / f, had["nums"] or {"error": had["why"]})
    return fresh


def book_score(st: dict, exp: dict, record: str) -> str:
    """The experiment's one row on the scoreboard, at its close-out. An
    experiment that ended on a defect leaves no number to compare with:
    nothing showed its output was earned."""
    s, r = st.get("score") or {}, ruler_cfg()
    if not s or not r:
        return ""
    ended = exp.get("outcome") not in FINISHED
    row = score_out(s["out"], exp["title"], record, nums=s["nums"],
                    failed=s["why"] or (
                        f"the experiment ended: {exp.get('reason', '')[:160]}"
                        if ended else ""),
                    ruler=s["ruler"], commit=sh(
                        "git rev-parse --short HEAD").stdout.strip())
    exp["score"] = ruler.line(row, r)
    return exp["score"]


# What a goal's `reached` may read (preview.16, problem 5 again): six
# experiments of one project only gathered results into the one fixed
# file `reached` named ($103, 7.5 h), and three more did so in part.

FINISHED = ("done", "answered")
PATTERN = re.compile(r"[*?\[]")


def contract_sources(cfg: dict) -> list:
    """The files an experiment's contract answers for."""
    out = [str(c.get("source")) for c in cfg.get("criteria") or []
           if isinstance(c, dict) and c.get("source")]
    return list(dict.fromkeys(out + [score_file(cfg)] * bool(
        score_file(cfg))))


def goal_criteria(g: dict, gs: dict = None) -> list:
    """Goal.md's `reached`. A `source` written as a pattern
    (`results/*/score.json`) is read from the newest finished experiment
    whose own contract names a matching file that holds the metric: what
    its final audit covered, and never a file nobody answers for."""
    gs = gs if gs is not None else load(GSTATE, {}) or {}
    out = []
    for c in g.get("reached") or []:
        if isinstance(c, dict) and PATTERN.search(str(c.get("source", ""))):
            c = {**c, **newest_source(c, gs)}
        out.append(c)
    return out


def newest_source(c: dict, gs: dict) -> dict:
    for e in reversed(gs.get("experiments") or []):
        if e.get("outcome") not in FINISHED or not e.get("record"):
            continue
        cfg = read_contract(ROOT / "journal" / "raw"
                            / Path(e["record"]).stem / "Experiment.md") or {}
        for src in contract_sources(cfg):
            if not fnmatch.fnmatchcase(src, str(c["source"])):
                continue
            r = check_criteria({"criteria": [{**c, "source": src}]})[1][0]
            if r["ok"] or ("reports" not in c and r["actual"] is not None):
                return {"source": src, "experiment": e["n"]}
    return {}


def keep_scores() -> None:
    """Have git hold the scoreboard before a row is written: an untracked
    one reads as the session's uncommitted work."""
    p = shlex.quote(ruler.SCORES)
    if sh(f"git ls-files -- {p}").stdout.strip():
        return
    (ROOT / ruler.SCORES).parent.mkdir(parents=True, exist_ok=True)
    (ROOT / ruler.SCORES).touch()
    sh(f"git add -f -- {p} && git commit -m "
       f"'chore(ruler): the scoreboard' -- {p}")


def score_out(out: str, what: str, by: str, mark: str = "",
              failed: str = "", nums: dict = None, **more) -> dict:
    """Run the ruler on `out` and book the row: the driver's, never a
    session's. `failed`: what made the output is why there is none.
    `nums`: the driver scored it already."""
    r = ruler_cfg()
    best = ruler.board(r, ROOT)["best"]
    nums, why = ({}, failed) if failed else (nums, "") if nums \
        else ruler.run(r, out, ROOT)
    value = nums.get(r["main"])
    row = ruler.add({
        "ts": now(), "by": by, "mark": mark, "what": " ".join(what.split()),
        "out": str(out), "value": value, "scores": nums,
        "verdict": "failed" if why else ruler.verdict(value, best, r),
        "best_was": (best or {}).get("n"), "why": why,
        "ruler": ruler.key(r, ROOT),
        "commit": sh("git rev-parse --short HEAD").stdout.strip(),
        **more}, ROOT)
    event("scored", detail=ruler.line(row, r))
    return row


def phase_ruler(args: list, argv: list, tail) -> None:
    """`loop.py ruler`: the scoreboard; `ruler set`: the user's ruler;
    `ruler score`: an output that already exists."""
    def opt(name):
        return next((a.split("=", 1)[1] for a in argv
                     if a.startswith(name + "=")), None)
    sub = args[1] if len(args) > 1 else ""
    if sub and os.environ.get("CDD_ROLE"):
        die("the ruler is the user's and its rows are the driver's; a loop "
            "role reads `loop.py ruler` and changes neither.")
    if sub == "set":
        if (load(ROOT / PAIR, {}) or {}).get("explore"):
            die("an exploration is open: the ruler stands still while "
                "trials are compared with it. `loop.py pair end` first.")
        noise = opt("--noise")
        r = {"command": ("" if not tail else tail[0] if len(tail) == 1
                         else shlex.join(tail).replace("'{out}'", "{out}")),
             "main": opt("--main") or "",
             "better": "lower" if "--lower" in argv else "higher"}
        with contextlib.suppress(ValueError, TypeError):
            r["noise"] = float(noise)
        if opt("--files"):
            r["files"] = [x for x in opt("--files").split(",") if x]
        gone = [x for x in r.get("files", []) if not (ROOT / x).is_file()]
        bad = ruler.problems(r) + [f"--files: no file {x}" for x in gone]
        if bad:
            die("usage: loop.py ruler set --main=<key> --noise=<x> [--lower] "
                "[--files=a,b] -- <command with {out}>\n  - "
                + "\n  - ".join(bad))
        path = ROOT / ".claude" / "cdd.json"
        cfg = load(path, None) if path.exists() else {}
        if not isinstance(cfg, dict):
            die(".claude/cdd.json does not parse: fix it first")
        path.parent.mkdir(parents=True, exist_ok=True)
        save(path, {**cfg, "ruler": r})
        print(f"the ruler: `{r['command']}`, deciding on {r['main']} "
              f"({r['better']} is better, noise {r['noise']:g})\n  made of: "
              f"{', '.join(ruler.files(r, ROOT)) or 'the command alone'} -- "
              f"change one and older scores no longer compare\n  commit "
              f".claude/cdd.json, then score the simplest way:\n  python3 "
              f".claude/driver/loop.py ruler score --as=simplest \"<what it "
              f"is>\" <its output directory>")
        return
    r = ruler_cfg()
    if not r:
        die("this project has no ruler. `loop.py ruler set --main=<key> "
            "--noise=<x> -- <command with {out}>`: a command that scores "
            "one output directory and prints a JSON object of numbers.")
    if sub == "score":
        what, out = " ".join(args[2:-1]).strip(), args[-1]
        mark = opt("--as") or ""
        if len(args) < 4 or mark not in ("",) + ruler.MARKS:
            die('usage: loop.py ruler score [--as=simplest|ceiling] "<what '
                'was scored>" <output directory>')
        src = inside_project(out)
        if src is None or not src.exists():
            die(f"no output at {out} inside this project")
        row = score_out(out, what, "hand", mark)
        print(ruler.line(row, r) + f"\n  booked in {ruler.SCORES}: commit it")
        if row["why"]:
            sys.exit(1)
        return
    if sub:
        die("usage: loop.py ruler | ruler set ... | ruler score ...")
    b = ruler.board(r, ROOT)
    print(f"ruler    {r['command']}\n         {ruler_line()}")
    for x in b["rows"][-30:]:
        print(f"  {x.get('ts', '')[:16]}  {ruler.line(x, r)}")
    old = len(ruler.rows(ROOT)) - len(b["rows"])
    if old:
        print(f"  ({old} row(s) of an earlier ruler do not compare)")


# ---------- Findings.md: what the project knows (8.4.0-preview) ---------

FINDINGS_SECTIONS = (("known", "Known", "K"), ("ruled_out", "Ruled out", "X"),
                     ("open", "Open", "U"), ("history", "History", ""))
FINDING = re.compile(r"^- ([KXU]\d+)\b\s*(.*)$")
# preview.2: an entry is one line; the record keeps the detail. The T2
# toy wrote one of 1,315 characters, and four toy experiments made a
# 1,390-word Findings.md: the ledger shape again, unless bounded.
# preview.15 (journal/retro-20261217-twaiocrv2.md, problem 7.1): the rest
# was dropped without a word. 48 entries of one project were cut, 32 of
# them the owner's decisions and trials -- the numbers of its most
# important measurement among them. The whole text now goes to
# journal/findings/<id>.md and the entry points at it.
FINDING_MAX = 400
FINDINGS_WHOLE = "journal/findings"
FINDINGS_WARN_WORDS = 3000
FINDINGS_HEAD = (
    "# Findings\n\n_What this project knows now, toward the direction in "
    "Concept.md. The driver writes this file from each experiment's "
    "close-out; no session edits it. Ids are permanent. Ruled out is never "
    "moved: it is what the next experiment must not pay for again._\n")


def findings_read() -> dict:
    """{section: [(id, rest-of-line)]} plus `reviewed` (the date of the
    last sign-off, from the `Last reviewed:` line)."""
    d = {k: [] for k, _, _ in FINDINGS_SECTIONS}
    d["reviewed"] = ""
    try:
        text = FINDINGS.read_text()
    except OSError:
        return d
    m = re.search(r"^Last reviewed: (\S+)", text, re.M)
    d["reviewed"] = m.group(1) if m else ""
    titles = {t.lower(): k for k, t, _ in FINDINGS_SECTIONS}
    sec = None
    for line in text.splitlines():
        h = re.match(r"^## (.+?)\s*$", line)
        if h:
            sec = titles.get(h.group(1).lower())
            continue
        f = FINDING.match(line)
        if sec and f:
            d[sec].append((f.group(1), f.group(2)))
    return d


def findings_write(d: dict) -> None:
    out = [FINDINGS_HEAD.rstrip("\n"), ""]
    if d.get("reviewed"):
        out += [f"Last reviewed: {d['reviewed']}", ""]
    for k, title, _ in FINDINGS_SECTIONS:
        out += [f"## {title}", ""]
        out += [f"- {i} {rest}" for i, rest in d.get(k, [])]
        if d.get(k):
            out.append("")
    FINDINGS.write_text("\n".join(out).rstrip() + "\n")


def findings_next_id(d: dict, prefix: str) -> str:
    nums = [int(i[1:]) for k, _, _ in FINDINGS_SECTIONS for i, _ in d[k]
            if i[0] == prefix]
    return f"{prefix}{max(nums, default=0) + 1}"


def findings_add(d: dict, section: str, text: str, source: str) -> str:
    """Append one entry; returns its id ("" when the text is already
    there, so a repeated backlog line does not become a second entry)."""
    prefix = dict((k, p) for k, _, p in FINDINGS_SECTIONS)[section]
    whole, text = str(text).strip(), " ".join(str(text).split())
    fid = findings_next_id(d, prefix)
    cut = len(text) > FINDING_MAX               # preview.2: one line
    if cut:
        whole_at = f" … (whole: {FINDINGS_WHOLE}/{fid}.md)"
        text = clip(text, FINDING_MAX, whole_at)
    if not text or any(text.split(" … (whole: ")[0] in rest
                       for k, _, _ in FINDINGS_SECTIONS for _, rest in d[k]):
        return ""
    if cut:
        p = ROOT / FINDINGS_WHOLE / f"{fid}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {fid}\n\n{whole}\n\n_source: {source}, "
                     f"{now()[:10]}_\n")
    d[section].append((fid, f"{text} — source: {source}, {now()[:10]}"))
    return fid


def findings_move(d: dict, fid: str, note: str) -> bool:
    """Move an entry to History with `note`. Ruled out never moves."""
    for k in ("known", "open"):
        for j, (i, rest) in enumerate(d[k]):
            if i == fid:
                d[k].pop(j)
                d["history"].append((i, f"{rest} → {note}"))
                return True
    return False


def apply_findings(delta, source: str) -> list:
    """Apply a close-out Evaluator's draft (D5). Returns what was done,
    one line each, for the commit and the digest. The driver assigns the
    ids; an id the draft names that is not live is skipped and said so.

    delta = {"add": [{"section": known|ruled_out|open, "text": ...}],
             "supersede": [{"id": ..., "why": ...}],
             "answer": {"id": "U3", "status": answered|partial|unanswered,
                        "how": ...}}
    """
    if not isinstance(delta, dict):
        return ["(no findings draft)"]
    d = findings_read()
    done = []
    for a in delta.get("add") or []:
        if isinstance(a, dict) and a.get("section") in ("known", "ruled_out",
                                                        "open"):
            fid = findings_add(d, a["section"], a.get("text", ""), source)
            if fid:
                done.append(f"+{fid}")
    for s_ in delta.get("supersede") or []:
        if isinstance(s_, dict):
            ok = findings_move(d, str(s_.get("id")),
                               f"superseded ({source}): {s_.get('why', '')}")
            done.append(f"{s_.get('id')}→History" if ok
                        else f"(skipped {s_.get('id')}: not Known/Open)")
    ans = delta.get("answer")
    if isinstance(ans, dict) and ans.get("id"):
        how = " ".join(str(ans.get("how", "")).split())
        if ans.get("status") == "answered":
            ok = findings_move(d, str(ans["id"]),
                               f"answered ({source}): {how}")
            done.append(f"{ans['id']} answered" if ok
                        else f"(answer for {ans['id']}: not Open)")
        else:
            for j, (i, rest) in enumerate(d["open"]):
                if i == ans["id"]:
                    d["open"][j] = (i, f"{rest} [{source}: "
                                       f"{ans.get('status', '?')}: {how}]")
                    done.append(f"{i} {ans.get('status', '?')}")
    findings_write(d)
    return done


# ---------- gate 3: preflight (environment preconditions) -------------

def preflight(cfg: dict, resume: bool = False) -> None:
    """Layer-B preflight: what THIS goal needs before it can start.

    Each check is a shell command; exit 0 = pass. Runs on every driver
    start INCLUDING resume (.env goes stale, endpoints go down, Docker
    daemons die). Fail-closed: any failure aborts before a single model
    call is spent.

    SECRETS: only the check's name and exit code are logged. A check
    must not print credentials; the driver deliberately discards its
    stdout/stderr so a badly written check cannot leak a key into
    events.jsonl or logs/driver.log (governance.md section 2).
    """
    checks = cfg.get("preflight", [])
    if not checks:
        event("preflight_none",
              detail="the experiment contract declared no preconditions")
        return
    failed = []
    for c in checks:
        # v8.1.19: a check tagged `"when": "first-start"` is skipped on
        # resume. "`<dir>` absent" preconditions go FALSE by design the
        # moment ticket 1 runs, so every driver restart failed on them
        # and needed a hand-edit of the worktree's goal.json -- ten
        # STAGES loops, ~16 restarts, each an iteration plus an edit
        # (journal/retro-20261015-cross-project.md, B8; JEV loops 4, 9).
        # Everything else still runs on every start: .env goes stale,
        # endpoints go down, Docker daemons die.
        if resume and c.get("when") == "first-start":
            event("preflight_skipped",
                  detail=f"{c['name']} -- first-start only; this is a "
                         f"resume")
            continue
        rc = sh(c["run"]).returncode
        event("preflight",
              detail=f"{'ok  ' if rc == 0 else 'FAIL'} {c['name']}")
        if rc != 0:
            failed.append(f"{c['name']} (exit {rc}) -- {c['run']}")
    if failed:
        die("Preflight failed. Nothing was planned and nothing was "
            "spent.\n  - " + "\n  - ".join(failed)
            + "\n\n  Fix the environment, then start the driver again.")


# ---------- gate 4: the success criteria themselves -------------------

def inside_project(source) -> "Path | None":
    """A criterion's `source` as a path inside the project, or None.

    8.2.2. `ROOT / "/tmp/x.json"` is `/tmp/x.json`: an absolute source
    replaced the root, and `/tmp` is scratch every role may write, so
    any session could forge the evidence the loop stops on. Lexical on
    purpose -- a `results/` that is a symlink to a data disk is still
    inside the project.
    """
    root = os.path.abspath(ROOT)
    path = os.path.abspath(os.path.join(root, str(source)))
    if path != root and not path.startswith(root + os.sep):
        return None
    return Path(path)


def check_criteria(cfg: dict):
    """Read every criterion straight off disk. No model involved.

    Returns (all_ok, results). Fail-closed: a missing source file, an
    unparseable file, or an absent metric is a FAILURE, never a pass.

    This is necessary but NOT sufficient: it proves the number met the
    threshold, not that the number was earned. Provenance (was this
    metric actually produced by the harness, or hand-written?) remains
    the Evaluator's job. Keep both.
    """
    results = []
    for c in cfg.get("criteria", []):
        rec = {"metric": c["metric"], "op": c["op"], "value": c["value"],
               "source": c["source"], "actual": None, "ok": False,
               "why": ""}
        src = inside_project(c["source"])
        if src is None:
            rec["why"] = "source must be a path inside the project"
            results.append(rec)
            continue
        if not src.exists():
            rec["why"] = "source file does not exist"
            results.append(rec)
            continue
        data = load(src, None)
        if data is None:
            rec["why"] = "source file is not readable JSON"
            results.append(rec)
            continue
        if "reports" in c:                                  # preview.12
            nested = data.get("metrics") if isinstance(data, dict) else None

            def held(k):
                v = nested[k] if isinstance(nested, dict) and k in nested \
                    else (data.get(k) if isinstance(data, dict) else None)
                return v not in (None, "") and not (
                    isinstance(v, float) and not math.isfinite(v))
            missing = [k for k in c["reports"] if not held(k)]
            rec["actual"], rec["ok"] = len(missing), not missing
            if missing:
                rec["why"] = ("the file holds no value for: "
                              + ", ".join(missing[:8])
                              + (f" (+{len(missing) - 8})"
                                 if len(missing) > 8 else ""))
            results.append(rec)
            continue
        actual = None
        if isinstance(data, dict):
            # 8.2.2: a metric PRESENT under `metrics` is the answer,
            # `null` included -- a recorder's failure path writes null,
            # and falling back to a top-level key of the same name read
            # the stale number instead.
            nested = data.get("metrics")
            if isinstance(nested, dict) and c["metric"] in nested:
                actual = nested[c["metric"]]
            else:
                actual = data.get(c["metric"])
        rec["actual"] = actual
        if actual is None:
            rec["why"] = f"metric '{c['metric']}' not in {c['source']}"
        elif isinstance(actual, bool):
            # 8.2.2: `True > 0.5` and `False >= 0` are true in Python.
            rec["why"] = "metric is a boolean, not a number"
        elif isinstance(actual, float) and not math.isfinite(actual):
            # 8.2.2: `NaN != 1` is true, and so is `inf >= 1e308`.
            rec["why"] = "metric is not a finite number"
        else:
            try:
                rec["ok"] = bool(OPS[c["op"]](actual, c["value"]))
                if not rec["ok"]:
                    rec["why"] = "threshold not met"
            except TypeError:
                rec["why"] = (f"cannot compare {actual!r} "
                              f"{c['op']} {c['value']!r}")
        results.append(rec)
    return (bool(results) and all(r["ok"] for r in results)), results


def criteria_line(r: dict) -> str:
    return (f"{'ok  ' if r['ok'] else 'FAIL'} {r['metric']} {r['op']} "
            f"{r['value']} [{r['source']}] (actual={r['actual']}"
            + (f"; {r['why']}" if r["why"] else "") + ")")


def pending_line(r: dict, owner: str) -> str:
    """A criterion whose evidence is not this loop's to have produced
    yet. Deliberately not 'ok' and not 'FAIL' -- see criteria_due()."""
    return (f"pend {r['metric']} {r['op']} {r['value']} [{r['source']}] "
            f"-- {owner} has not run yet"
            + (f"; the file on disk reads {r['actual']}"
               if r["actual"] is not None else ""))


def crit_key(r: dict) -> str:
    """Identity of a criterion, for the green set and the regression
    guard.

    v8.1.12: this was the bare metric name (`loop.py:1177`), so two
    criteria measuring the same quantity in different files collapsed
    into one entry. Live in three loops of the aibench deployment: loop
    2 carried six criteria under four names (`accuracy` and `n_samples`
    once per benchmark), loop 5 thirteen under nine. Two consequences,
    both silent: a regression in one of a colliding pair is invisible
    while the other stays green, and `first_green` fires once for the
    pair -- so under `final-pass` cadence the second criterion's first
    green buys no provenance audit, which is the one moment v8.1.6 added
    that rule to catch (journal/from-aibench-retro-20260818.md, failure
    class 2).
    """
    return f"{r['metric']}@{r['source']}"


def green_set(st: dict) -> set:
    """`criteria_green` as keys, dropping anything written before
    v8.1.12.

    A loop mid-flight over the upgrade has bare metric names in its
    state. Dropping them makes those criteria read as first-green again
    -- at worst one extra audit, never a false regression, which is what
    keeping them would produce on the very next iteration.
    """
    return {k for k in st.get("criteria_green", []) if "@" in k}


def slug(cfg: dict) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", cfg.get("goal", "loop").lower())
    return s[:40].strip("-") or "loop"


def notify_gap() -> str:
    """Empty when push is configured; a warning when it is not."""
    if NOTIFY.exists():
        return ""
    return ("no push configured -- copy .claude/driver/notify.sh.example "
            "to notify.sh, or nothing will tell you an experiment ended, "
            "the goal finished, or the machine stopped")


# ---------- isolation --------------------------------------------------

# 8.3.3: one driver per tree. `start` for goal B while goal A's loop held
# the `<repo>-loop` worktree kept A's goal.json (seed_goal_files never
# overwrites), found no tmux session under B's name, and launched a
# second driver on A's loop-state.json -- two processes saving one state
# file. Found while designing parallel loops (2026-12-03). The lock is a
# flock on a file in the tree's own git dir: never tracked, never in a
# .gitignore, and released by the kernel when the driver dies.
_DRIVER_LOCK = []                   # the held descriptor, kept open


def driver_lock_path(root: Path = None) -> Path:
    root = root or ROOT
    r = subprocess.run(["git", "-C", str(root), "rev-parse",
                        "--absolute-git-dir"], text=True,
                       capture_output=True)
    gd = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() \
        else root / "logs"
    gd.mkdir(parents=True, exist_ok=True)
    return gd / "cdd-driver.lock"


def driver_running(root: Path = None) -> str:
    """Who holds `root`'s driver lock ("pid N since T"), or ""."""
    path = driver_lock_path(root)
    if not path.exists():
        return ""
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return path.read_text().strip() or "a driver"
    finally:
        os.close(fd)                # closing drops a lock we just took
    return ""


def hold_driver_lock() -> None:
    """Take this tree's driver lock for the life of the process, or die."""
    path = driver_lock_path()
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        die(f"Another driver is already running in this tree "
            f"({path.read_text().strip() or 'holder unknown'}).\n"
            f"  Two drivers on one loop-state.json overwrite each other's "
            f"state. Stop it first\n  (loop.py stop) if you mean to "
            f"restart.")
    os.ftruncate(fd, 0)
    os.write(fd, f"pid {os.getpid()} since {now()}".encode())
    _DRIVER_LOCK.append(fd)


def in_linked_worktree() -> bool:
    """True when this tree is a linked worktree rather than the primary
    checkout. Shared by require_isolation, `start` and `check`."""
    common = sh("git rev-parse --git-common-dir").stdout.strip()
    gitdir = sh("git rev-parse --git-dir").stdout.strip()
    return bool(common and gitdir and common != gitdir)


def require_isolation(cfg: dict, allow_here: bool) -> None:
    """Refuse to drive the primary working tree.

    The driver commits with `git add -A`, so anything loose in the tree
    joins the loop's history. A linked worktree contains that. This
    gate DETECTS rather than creates: an untested re-exec inside the
    process that owns every commit is the wrong place to be clever.
    """
    if allow_here or os.environ.get("CDD_ALLOW_PRIMARY"):
        event("isolation_waived", detail="running in the primary tree")
        return
    if in_linked_worktree():
        event("isolation_ok", detail="linked worktree")
        return
    die(f"Refusing to run in the primary working tree.\n"
        f"  The driver commits with `git add -A`; a loop belongs in its\n"
        f"  own worktree so a runaway cannot touch your main checkout.\n\n"
        f"  python3 .claude/driver/loop.py start\n\n"
        f"  (that creates ../{ROOT.name}-loop on branch "
        f"loop/{slug(cfg)} and starts the driver there)\n\n"
        f"  Override (not recommended): loop.py --here")


# ---------- claude sessions -------------------------------------------

def denials_seen() -> int:
    """How many authority denials the hook has logged so far.

    v8.1.9. The hook appends one line per denial to logs/denials.log;
    counting around a session turns that into an event, so a denial --
    a real breach OR a hook false positive -- is visible in `status`
    instead of buried in a transcript. The 2026-08-02 `2>&1` false
    positive killed a paid Evaluator audit and left no trace anywhere
    the driver could see.
    """
    # v8.1.16: count RECORDS, not lines. The hook writes one line per
    # denial now (log_denial), but a log written by an older hook -- or
    # by a multi-line command it did not escape -- still reads as one
    # denial per record: a record starts with its ISO timestamp
    # (journal/from-agentrl-retro-20260902.md, problem 9).
    return len(denial_records())


def denial_records() -> list:
    """Every record in logs/denials.log, one string each (v8.1.18). A
    record starts with its ISO timestamp; continuation lines an older
    hook wrote belong to the record above them and are not counted."""
    try:
        with (ROOT / "logs" / "denials.log").open() as f:
            return [ln.rstrip("\n") for ln in f if ln[:4].isdigit()]
    except OSError:
        return []


def session_errored(out: dict) -> bool:
    """True when the CLI's JSON result reports the session itself failed
    (upstream error, not a verdict). See claude(), v8.1.17."""
    return bool(out.get("is_error")) or \
        str(out.get("subtype", "")).startswith("error")


def claude(st: dict, role: str, prompt: str, boundary: str = "",
           timeout: int = 7200, tier: str = "", panel_model: str = "",
           cwd=None) -> str:
    """Spawn one fresh headless session with hook-enforced authority.

    Bills the session onto the CALLER'S state dict.

    v8.1.1: this used to `load(STATE)` a private copy, add the cost and
    save it. Every phase function then saved the dict `main()` loaded at
    startup, wiping that write -- so `spent_usd` was reset toward zero
    at each phase boundary and `max_usd` was compared against a number
    that never accumulated (metered since 8.0, enforced in 8.1, correct
    in neither). The fix is ONE in-memory dict rather than a smarter
    merge: with a single writer, `save(STATE, st)` from anywhere is
    consistent and no field needs special monotonic semantics.
    """
    cfg = experiment_cfg()
    key, model, effort = session_choice(cfg, role, tier)   # 8.2.1
    if panel_model:                          # preview.3: a panel member
        key, model = f"{role}_panel", panel_model
    sys_prompt = (AGENTS / f"cdd-{role}.md").read_text()
    prompt += language_note() + forbid_note()              # preview.14, .16
    env = {**os.environ, "CDD_ROLE": role, "CDD_BOUNDARY": boundary}
    if cwd:
        env["CLAUDE_PROJECT_DIR"] = str(cwd)
    # v8.1.18: the prompt travels on STDIN, not argv. A replan prompt
    # carries the ledger, the Evaluation and the reason, and at 128 KB+
    # it hit the kernel's argument limit (E2BIG): the driver crashed,
    # the replan counter was already incremented, and the loop resumed
    # one replan poorer -- in three deployments (STAGES s8 20:52, NVFP4
    # L5, JEV loop 5), each patching its own copy
    # (journal/retro-20261015-cross-project.md, B2). `claude -p` with
    # no positional reads the prompt from stdin; nothing else changes.
    backend, model_id = split_model(model)                # 8.3.0
    PROBE_HOST[0] = BACKENDS[backend][1]
    if backend == "claude":
        cmd = ["claude", "-p", "--model", model_id, "--effort", effort,
               "--append-system-prompt", sys_prompt,
               "--output-format", "json",
               "--dangerously-skip-permissions"]  # hook = enforcement layer
        # 8.2.2: one session may spend at most what the loop has left.
        # `max_usd` was only read BETWEEN sessions, so a single runaway
        # session could pass it by any amount. The CLI checks at turn
        # boundaries; a session that hits it returns `error_max_budget_usd`
        # (see _dispatch_twice, and cli_contract.sh for the shape).
        cap = PAIR_AUDIT_USD if st.get("kind") == "pair" else (
            goal_cfg() if st.get("kind") == "goal"
            else cfg).get("budgets", {}).get("max_usd")
        goal_left = ((load(GSTATE, {}) or {}).get("caps") or {}).get("max_usd")
        if _CLOSING[0] and is_number(cap) and is_number(goal_left):
            cap = max(cap, goal_left)                      # preview.16
        if is_number(cap):
            left = max(0.01, cap * (1 + _FINAL_RESERVE[0])
                       - st.get("spent_usd", 0.0))
            cmd += ["--max-budget-usd", f"{left:.2f}"]
        if role in DISALLOWED_TOOLS:
            cmd += ["--disallowedTools", DISALLOWED_TOOLS[role]]
    else:
        cmd, prompt = other_cli(backend, model_id, effort, role,
                                sys_prompt + "\n\n---\n\n" + prompt)
    spent_before = st.get("spent_usd", 0.0)
    # v8.1.2c: the only thing worse than a slow phase is a phase you
    # cannot see. Nothing was emitted between loop_start and the human
    # gate, so `status` looked identical whether the Planner was
    # thinking or the driver was dead. One line per session is the
    # cheapest heartbeat there is.
    event("session", detail=f"{key} ({model}, effort {effort}) started")
    # v8.1.17: per-role time and spend, visible while it runs. `status`
    # shows "planner running 20m" from `session_running`, and a table of
    # sessions / minutes / spend per role from `roles` (user request,
    # 2026-09-18).
    t0 = time.time()
    st["session_running"] = {"role": role, "model": model,
                             "effort": effort, "started_epoch": t0}
    save(state_file(st), st)
    denials_before = denials_seen()
    marks = git_marks()                                     # preview.7
    # v8.1.19: a connectivity death is a WAIT, not an attempt. The
    # one-shot re-dispatch below bridges a sub-minute blip; a 37-minute
    # DNS outage produced six dead Generator dispatches = three
    # "attempts", a dead cap-adjudicator and an escalation, twice in one
    # deployment and 11 of 16 escalations in another (NVFP4 L2, L5; DF
    # M0/M1a; journal/retro-20261015-cross-project.md, B3). When the
    # failure text is the connectivity class, the driver stops its
    # clock, probes every NETWORK_PROBE_SECONDS until the API answers
    # (cap: budgets.max_network_wait_min, hot-reloadable), and
    # re-dispatches. Only a wait that runs out is a dead session.
    waited_from = None
    while True:
        out, why = _dispatch_twice(st, role, cmd, env, prompt, timeout,
                                   cwd=cwd)
        if out is not None or not CONNECTIVITY.search(why):
            break
        cap_min = {**(project_cfg().get("budgets") or {}),
                   **(goal_cfg().get("budgets") or {}),
                   **(experiment_cfg().get("budgets") or {})}.get(
            "max_network_wait_min", MAX_NETWORK_WAIT_MIN)
        if waited_from is None:
            waited_from = time.time()
            clock_stop(st)                 # an outage is not driver time
            event("network_wait", detail=f"{role}: {why} -- waiting for "
                                          f"connectivity, up to {cap_min} "
                                          f"min, probing every "
                                          f"{NETWORK_PROBE_SECONDS}s")
        up = False
        while not up and time.time() - waited_from < cap_min * 60:
            time.sleep(NETWORK_PROBE_SECONDS)
            up = network_up()
        if not up:
            st["session_died_why"] = (f"connectivity not restored within "
                                      f"{cap_min} min ({why})")
            event("network_wait_exhausted", detail=st["session_died_why"])
            clock_start(st)
            break
        event("network_restored",
              detail=f"after {(time.time() - waited_from) / 60:.0f} min "
                     f"-- re-dispatching {role}")
        clock_start(st)
        waited_from = None
    git_restore(marks, key)                                 # preview.7
    if out is None and "session_died_why" not in st:
        st["session_died_why"] = why
    if out is not None:
        st.pop("session_died_why", None)
    r = _LAST_RUN[0]
    st["session_died"] = out is None
    st.pop("session_running", None)
    minutes = (time.time() - t0) / 60
    usd = out.get("total_cost_usd", 0.0) if isinstance(out, dict) else 0.0
    # 8.2.2: a dispatch that errored but was billed went to spent_usd
    # and not to its role; the role table then summed to less than the
    # loop had spent.
    usd += st.get("spent_usd", 0.0) - spent_before
    usage = out.get("usage") if isinstance(out, dict) else None
    tokens = {short: usage.get(key, 0) for short, key in (
        ("input", "input_tokens"),
        ("cache_write", "cache_creation_input_tokens"),
        ("cache_read", "cache_read_input_tokens"),
        ("output", "output_tokens"))} if isinstance(usage, dict) else {}
    tot = st.setdefault("roles", {}).setdefault(
        key, {"sessions": 0, "minutes": 0.0, "usd": 0.0})
    tot["sessions"] += 1
    tot["minutes"] = round(tot["minutes"] + minutes, 2)
    tot["usd"] = round(tot["usd"] + usd, 4)
    # preview.7: the models that ran, not the one configured now (a
    # mid-goal change showed every session on the new model)
    used = tot.setdefault("models", {})
    used[model] = used.get(model, 0) + 1
    event("session_done", detail=f"{key} finished in {minutes:.1f}m, "
                                 f"${usd:.2f}"
                                 + ("" if backend in METERED else
                                    f" (unmetered: {backend})"),
          minutes=round(minutes, 2),
          usd=round(usd, 4), **({"tokens": tokens} if tokens else {}))
    new_denials = denial_records()[denials_before:]
    if new_denials and not cwd:   # a panel reports its own, once (preview.3)
        quoted = "; ".join(
            " | ".join(f for f in ln.split("\t")[2:5] if f)[:240]
            for ln in new_denials)
        event("hook_denials",
              detail=f"{role}: {len(new_denials)} authority denial(s) -- "
                     f"{quoted}")
    if out is None:
        save(state_file(st), st)
        return getattr(r, "stdout", "") or ""
    st["spent_usd"] = round(st.get("spent_usd", 0.0)
                            + out.get("total_cost_usd", 0.0), 4)
    save(state_file(st), st)   # the same dict every caller holds
    return out.get("result", "")


# The CLI's connectivity failures, as their text reaches the driver. An
# API 529 (overloaded) is the same class: nothing about the ticket is
# wrong, and the next attempt will not change the outcome either.
CONNECTIVITY = re.compile(
    r"EAI_AGAIN|ENOTFOUND|ECONNRESET|ECONNREFUSED|ETIMEDOUT|"
    r"Can't reach|Could not connect|Connection error|fetch failed|"
    r"getaddrinfo|\b529\b|overloaded", re.I)
MAX_NETWORK_WAIT_MIN = 120
NETWORK_PROBE_SECONDS = 60
_LAST_RUN = [None]              # the last subprocess result, for callers
TimeoutExpired = subprocess.TimeoutExpired   # the suite stubs `subprocess`
BUDGET_EXHAUSTED = "error_max_budget_usd"

# 8.2.2: tools a role is dispatched WITHOUT. The agent file's `tools:`
# line is text inside a system prompt under `claude -p`, so it limited
# nothing. Only the Monitor is listed: it reads a log tail and answers,
# and every other role's writes are the hook's to decide.
DISALLOWED_TOOLS = {}            # 8.4.0-preview: the read-only Monitor is gone


def other_cli(backend: str, model: str, effort: str, role: str,
              prompt: str) -> tuple:
    """(argv, stdin) for a session on Cursor's or Antigravity's CLI.

    8.3.0, from cli_contract.sh against Cursor 2026.12.01 and agy
    1.5.21. Neither CLI has a system-prompt flag, so the role file leads
    the prompt. Neither has a per-session spend cap or a tool deny-list:
    the hook (`.cursor/hooks.json`, `.agents/hooks.json`) is the
    enforcement, and the Monitor runs in the CLI's read-only mode.
    Cursor names effort inside the model ID (`grok-4.7-high`); agy takes
    `--effort`. agy reads a prompt from stdin only as stream-json.
    """
    if backend == "cursor":
        cmd = ["agent", "-p", "--output-format", "json", "--force",
               "--trust", "--sandbox", "disabled", "--model", model]
        return cmd, prompt
    cmd = ["agy", "--input-format", "stream-json", "--output-format",
           "stream-json", "--dangerously-skip-permissions",
           "--model", model]
    # preview.3: agy's model IDs now carry the effort (`gemini-4-hydrogen-
    # high`), and agy refuses `--effort` that disagrees with it -- the
    # panel's agy member died twice on `--effort medium`. The ID wins.
    if not re.search(r"-(?:%s)$" % "|".join(EFFORT_LEVELS), model):
        cmd += ["--effort", effort]
    return cmd, json.dumps({"event": "user", "message": {
        "role": "user", "content": prompt}}) + "\n"


def session_result(argv0: str, stdout: str):
    """The CLI's result as Claude's JSON envelope -- `result`,
    `is_error`, `subtype`, `usage`, `total_cost_usd` -- or None."""
    if argv0 == "agy":
        res = None
        for line in (stdout or "").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("event") == "result":
                res = e.get("result")
        if not isinstance(res, dict):
            return None
        ok = res.get("status") == "SUCCESS"
        u = res.get("usage") or {}
        return {"result": res.get("response", "") if ok
                else str(res.get("error") or res.get("finished_reason")),
                "is_error": not ok,
                "subtype": "success" if ok else "error_" + str(
                    res.get("finished_reason") or "status"),
                "usage": {"input_tokens": u.get("input_tokens", 0),
                          "output_tokens": u.get("output_tokens", 0),
                          "cache_read_input_tokens":
                              u.get("cache_read_tokens", 0)},
                "total_cost_usd": 0.0}
    out = json.loads(stdout)
    if argv0 == "agent" and isinstance(out, dict):
        u = out.get("usage") or {}
        out["usage"] = {"input_tokens": u.get("inputTokens", 0),
                        "output_tokens": u.get("outputTokens", 0),
                        "cache_read_input_tokens": u.get("cacheReadTokens", 0),
                        "cache_creation_input_tokens":
                            u.get("cacheWriteTokens", 0)}
        out.setdefault("total_cost_usd", 0.0)
    return out


PROBE_HOST = ["api.anthropic.com"]      # the backend of the last dispatch


def network_up() -> bool:
    """One cheap probe: DNS plus a TLS handshake to the API host of the
    backend that last dispatched (8.3.0). Stubbed by the offline suite;
    never raises."""
    try:
        import socket
        with socket.create_connection((PROBE_HOST[0], 443),
                                      timeout=10):
            return True
    except OSError:
        return False


def _dispatch_twice(st: dict, role: str, cmd: list, env: dict,
                    prompt: str, timeout: int, cwd=None):
    """The v8.1.13/v8.1.17 dispatch: run, re-run once after a pause if
    the session died, bill what was billed. Returns (result dict or
    None, the last failure's one-line why)."""
    out, why = None, ""
    for attempt in (1, 2):
        try:
            r = subprocess.run(cmd, cwd=cwd or ROOT, env=env, text=True,
                               input=prompt,      # v8.1.18: never argv
                               capture_output=True, timeout=timeout)
        except TimeoutExpired:
            # 8.2.2: this propagated out of claude() and took the driver
            # down, orphaning any trial it was polling. A session that
            # used its whole timeout is not bought a second one.
            _LAST_RUN[0] = None
            why = f"{role}: timed out after {timeout} s"
            event("session_died", detail=f"{why} -- giving up")
            return None, why
        _LAST_RUN[0] = r
        try:
            out = session_result(cmd[0], r.stdout)
        except (json.JSONDecodeError, AttributeError, TypeError):
            out = None
        if isinstance(out, dict) and not session_errored(out):
            return out, ""
        err = str(out.get("result", ""))[:160] if isinstance(out, dict) \
            else ""
        if isinstance(out, dict):
            st["spent_usd"] = round(st.get("spent_usd", 0.0)
                                    + (out.get("total_cost_usd") or 0.0), 4)
            if out.get("subtype") == BUDGET_EXHAUSTED:
                # 8.2.2: the session hit --max-budget-usd, which is what
                # the loop had left. Re-dispatching meets the same cap
                # and is paid for again.
                why = (f"{role}: max_usd exhausted inside the session "
                       f"(${st['spent_usd']:.2f} spent)")
                event("session_died", detail=f"{why} -- giving up")
                return None, why
        out = None
        why = (f"{role}: exit {getattr(r, 'returncode', '?')}, "
               + (f"API error: {err}" if err else
                  f"no usable output{_tail(getattr(r, 'stderr', ''))}"))
        if attempt == 1:
            event("session_died", detail=f"{why} -- redispatching once")
            if SESSION_RETRY_SECONDS:
                time.sleep(SESSION_RETRY_SECONDS)
        else:
            event("session_died", detail=f"{why} -- giving up")
    return None, why


# v8.1.18: the not-done marker ` [ ]` is part of the grammar too. The
# pattern accepted only the driver's own ` [x]`, so a Planner that wrote
# `### Phase 1, Step 1 [ ]: Title` -- the natural checklist form --
# produced a plan with ZERO parseable tickets and an escalation, in
# three deployments (EBFT M1, STAGES s4-ebft-smoke2, NVFP4 L6), each
# losing one Planner session and each patching its own copy
# (journal/retro-20261015-cross-project.md, B1). Done is `[x]` only.
# 8.2.8: a checkbox BEFORE the id (`### [ ] Phase 1, Step 1: Title`)
# is the same marker in the other natural place. It parsed as zero
# tickets and cost a Planner session plus a replan (toy run on 8.2.7,
# 2026-12-01). Group 1 is the leading marker, group 3 the trailing one.
TICKET = re.compile(r"^#{2,4} (?:\[([ x])\] )?(Phase \d+, Step \d+)"
                    r"( \[[ x]\])?: (.+)$", re.M)


# preview.15 (journal/retro-20261217-twaiocrv2.md, problem 7.4): what looks
# like a ticket and is not one. `### Phase 2, Step 1 Trial: ...` joined
# the ticket before it, whose Generator then launched its Trial before
# the commit -- twice, a replan each time. Only a plan with NO ticket was
# refused.
TICKET_LIKE = re.compile(
    r"^#{1,6}[ \t]+(?:\[[ xX]?\][ \t]*)?[*_`]*Phase[ \t]+\d+[ \t]*[,.:;–—-]*"
    r"[ \t]*Step[ \t]+\d+.*$", re.M | re.I)
FENCED = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.M | re.S)


def stray_headings(plan_text: str) -> list:
    """Headings that name a Phase and a Step in a form tickets() does not
    read, outside code blocks."""
    return [m.group(0) for m in TICKET_LIKE.finditer(FENCED.sub("", plan_text))
            if not TICKET.match(m.group(0))]


def mark_done(plan_text: str, tid: str) -> str:
    """Rewrite one ticket's heading to carry ` [x]`, replacing a ` [ ]`
    the Planner wrote rather than adding a second marker."""
    # v8.1.4: mark at whatever level the heading was written at. This
    # used to be a literal `### ` replace, which is the trap in
    # tolerating other levels in TICKET: the ticket would parse but
    # never mark, so phase_iterate would re-run it until the cap.
    return re.sub(rf"^(#{{2,4}} )(?:\[ \] )?({re.escape(tid)})( \[ \])?:",
                  r"\1\2 [x]:", plan_text, count=1, flags=re.M)


def tickets(plan_text: str):
    """Yield (id, title, body, done) for each ticket, in order.

    v8.1.2: the driver marks a finished ticket by rewriting its heading
    to `### Phase 1, Step 2 [x]: ...`, which the old pattern could not
    match -- so a completed ticket vanished from this function entirely
    and `done` was never True for one. phase_iterate still terminated,
    because "unparseable" and "done" happen to coincide, but it was
    right by accident: anything that reads a plan for PROGRESS (a status
    view, a close-out summary) saw a truncated list, and on a finished
    plan saw nothing at all. The marker is now part of the grammar.
    """
    heads = list(TICKET.finditer(plan_text))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(plan_text)
        body = plan_text[m.start():end]
        # 8.2.2: the hand-written body marker counts only as the first
        # line under the heading. Anywhere in the body, a ticked bullet
        # inside a Spec marked the ticket done and skipped it silently.
        under = next((l for l in body.splitlines()[1:] if l.strip()), "")
        done = m.group(1) == "x" or m.group(3) == " [x]" \
            or under.startswith("- [x]")
        yield m.group(2), m.group(4), body, done


# 8.2.8: a Test Contract that says there is none, in any wording the
# Planner chooses -- `none`, `n/a`, `-`, `none -- no new code`, `- No
# application logic ... no Test Contract.` Only the exact words `none`,
# `n/a` and `-` used to count, so both sentence forms in one 8.2.7 plan
# asked for a red log and the first cost a RETRY (toy run, 2026-12-01).
# A contract that names a case (`->`, `→`) always counts as one.
NO_CONTRACT = re.compile(r"\s*(?:[-*]\s+)?(?:none|n/a|no|-)(?:\W|$)"
                         r"(?![\s\S]*(?:->|→))", re.I)


def field(body: str, name: str) -> str:
    """Value of one `**Name:**` ticket field, multi-line included.

    v8.1.1: the old pattern was `(.+)$` under re.M -- it took the first
    physical line and silently dropped the rest, quietly disarming any
    multi-line Monitor Profile. The value now runs to the next
    `**Field:**` or ticket heading.

    v8.1.4: the heading in that lookahead was literally `###`, so a plan
    written at any other level let the LAST field of the last ticket
    swallow the prose that followed it -- on a **Trial:** field, that is
    text appended to a command handed to Popen(shell=True).
    """
    # 8.2.4: a horizontal rule ends a field too. A ticket whose LAST
    # field was `**Boundary:** \`configs/x.json\`` followed by `---`
    # sent the rule into CDD_BOUNDARY; the entry then matched nothing
    # and the Generator's one Write was denied (toy_experiment on
    # 8.2.4, 2026-11-10). The driver's own boundary_paths() happened
    # to strip it, so the plan gate and the hook disagreed.
    m = re.search(rf"^\*\*{name}:\*\*[ \t]*(.*?)"
                  rf"(?=^\*\*[A-Z]|^#{{1,6}} |^-{{3,}}[ \t]*$|\Z)",
                  body, re.M | re.S)
    return m.group(1).strip() if m else ""


# ---------- gate 4: who is allowed to write the evidence ---------------

def boundary_paths(body: str) -> list:
    """A ticket's Boundary as comparable path prefixes.

    Mirrors boundary_env() in .claude/hooks/enforce_authority.py -- same
    markdown tolerance -- but also splits on newlines and drops list
    bullets, because a Boundary written as a bulleted list is a form the
    hook currently sees as one long entry. Reading MORE entries here is
    the fail-closed direction: every entry is one more way a ticket can
    be found to reach a criterion's source.
    """
    # 8.2.4: the entries are the field's first paragraph. field() runs
    # to the next field or heading, so whatever followed a ticket's LAST
    # field after a blank line -- a remark, an HTML comment -- arrived
    # here as one more "entry".
    first = re.split(r"\n[ \t]*\n", field(body, "Boundary"), 1)[0]
    raw = re.split(r"[,\n]", first)
    return [e for e in (x.strip().lstrip("-*").strip().strip("`'\"")
                        .strip().replace("\\", "/").lower() for x in raw)
            if e]


def boundary_is_none(body: str) -> bool:
    """`**Boundary:** none ...` -- a ticket that touches no file."""
    return bool(re.match(r"[`'\"\s]*none\b", field(body, "Boundary"), re.I))


def boundary_arg(body: str) -> str:
    """The Boundary as the hook receives it: the entries THIS file
    parsed, comma-joined.

    8.2.4: the dispatch passed the raw field, and the hook splits on
    commas only -- so a bulleted Boundary was one long entry to the hook
    and several to the driver, and the plan gate could accept what the
    hook then denied on every write. One parser now.
    """
    return "none" if boundary_is_none(body) \
        else ",".join(boundary_paths(body))


def covers(entry: str, path: str) -> bool:
    """True when a Boundary entry admits writes to `path`. Same rule as
    the hook's in_boundary(), for one entry."""
    # 8.2.3: a file or a directory, never a string prefix -- changed
    # together with the hook, so the plan gate cannot accept an
    # ownership the hook then denies on every write.
    entry = entry.rstrip("/")
    return path == entry or path.startswith(entry + "/")


def criterion_owners(cfg: dict, plan_text: str) -> list:
    """Per criterion, the tickets whose Boundary admits writes to its
    source: a list of (ticket_id, matching Boundary entries), in plan
    order. Parallel to cfg["criteria"].

    Extracted from plan_problems() in v8.1.12, which computed exactly
    this and threw it away after counting it. The map is what
    criteria_due() needs, and it is the only thing that knows which
    ticket OWES a criterion its evidence.
    """
    out = []
    for c in cfg.get("criteria", []):
        src = str(c.get("source", "")).strip().replace("\\", "/").lower()
        owners = []
        if src:
            for tid, _title, body, _done in tickets(plan_text):
                hits = [e for e in boundary_paths(body) if covers(e, src)]
                if hits:
                    owners.append((tid, hits))
        out.append(owners)
    return out


def criteria_due(cfg: dict, plan_text: str, current: str) -> list:
    """Per criterion, (is its evidence this loop's to have produced yet?,
    the ticket that owes it). Parallel to cfg["criteria"].

    v8.1.12, from journal/from-aibench-retro-20260818.md failure class 2.
    `check_criteria()` reads the file, not the run, so a criterion whose
    evidence a LATER ticket produces reads green off whatever is on disk
    -- and what is on disk is routinely a previous loop's committed
    artifact. Loop 3 iteration 1 went first-green on `passed`/`failed`
    off loop 2's `results/test-summary.json` while running a runtime
    probe that writes no test summary. Loop 6 did the same at iteration
    1, and then paid for it twice: the stale file was cleared, the
    regression guard read green->red and forced a RETRY, and the
    Generator stopped to say what this function now encodes --

        "`results/test-summary.json` [is] owned solely by Phase 2,
         Step 2 per `Plan.md`. This ticket's own Spec is fully
         implemented [...] the rejected criterion is not this ticket's
         evidence to produce [...] treat this as the guard defending
         forged evidence rather than a true regression."

    -- on ticket 1 of 9, in the loop that cost $70.89 and did not
    finish.

    A criterion that is not yet due is neither green NOR red: it is left
    out of the green set and out of the regression comparison, so the
    honest act of deleting stale evidence costs nothing. It becomes due
    the moment its owner runs, and every criterion is due by the final
    gate, which still requires all of them green.

    No owner means no ticket's Boundary names the file. That is legal
    and normal -- on an `experiment` goal the DRIVER launches the trial,
    so its metrics file belongs in no Boundary (task-ticket-format.md).
    Those are always due; staleness for them is caught before the loop
    starts, by evidence_gate().
    """
    done = {tid for tid, _t, _b, d in tickets(plan_text) if d}
    out = []
    for owners in criterion_owners(cfg, plan_text):
        if not owners:
            out.append((True, None))
            continue
        # plan_problems() rejects a plan with more than one owner before
        # any of this runs, so the first is the sole owner.
        tid = owners[0][0]
        out.append((tid == current or tid in done, tid))
    return out


PLACEHOLDER = re.compile(r"<[A-Za-z_][\w-]*>")


def plan_problems(cfg: dict, plan_text: str) -> list:
    """Who may write each criterion's evidence? At most one ticket, and
    it must name the file.

    v8.1.6, from the 2026-07-31 live run (problem 1). `results/` sat in
    the Boundary of four tickets. Ticket 2 -- a schema module and its
    unit tests -- therefore had write access to the evidence tree, and
    its test fixture landed a record with `acc=0.6` in the file the
    criteria are read from. Three criteria went green FOUR iterations
    before the harness that earns them existed, and stayed green until a
    real run overwrote them. The hook was not at fault; it enforced the
    Boundary it was given, and the Boundary was wrong.

    This is rule-bound, so it is decided here and not by a model
    (loop-protocol.md section 6). It is deliberately NOT the converse
    check -- "does some ticket actually WRITE this file?" -- which needs
    to understand a Run Command and stays with the Planner Self-Check in
    task-ticket-format.md. Zero owners is legal: on an experiment goal
    the DRIVER launches the trial, so the metrics file is written by no
    session and belongs in no Boundary.
    """
    problems = [
        f"`{h[:100]}` is not a ticket heading: the driver reads `### Phase "
        f"1, Step 2: <title>`, nothing between the number and the colon, "
        f"and joins anything else to the ticket before it."
        for h in stray_headings(plan_text)]                # preview.15
    todo = [i for i, _t, _b, done in tickets(plan_text) if not done]
    cap = size_limit("max_tickets", MAX_TICKETS)
    if len(todo) > cap:                                     # preview.12
        problems.append(
            f"{len(todo)} tickets are still to run, and a plan holds at "
            f"most {cap:g}: merge the ones no audit separates, or say in "
            f"Plan.md which part of the contract does not fit -- the "
            f"experiment then ends and the Strategist splits it")
    for c, owners in zip(cfg.get("criteria", []),
                         criterion_owners(cfg, plan_text)):
        src = str(c.get("source", "")).strip().replace("\\", "/").lower()
        if not src:
            continue
        if len(owners) > 1:
            problems.append(
                f"{len(owners)} tickets can write '{c['source']}' "
                f"({', '.join(t for t, _ in owners)}). Evidence for a "
                f"success criterion belongs to exactly one ticket -- the "
                f"one whose Run Command produces it. Remove it from the "
                f"Boundary of every other ticket.")
        elif owners and src not in owners[0][1]:
            tid, hits = owners[0]
            problems.append(
                f"{tid} reaches '{c['source']}' through the tree entry "
                f"'{hits[0]}'. Name the file, not the tree: a directory "
                f"Boundary lets any code that runs in that session -- a "
                f"test fixture, a stray default path -- write the "
                f"evidence its own criterion is judged on.")
    # preview.16: an experiment that may edit the scorer measures itself.
    r = ruler_cfg()
    for p in ruler.files(r, ROOT) if r and goal_moves(goal_cfg())[0] \
            != "ruler" else []:
        hit = [tid for tid, _t, body, done in tickets(plan_text)
               if not done and any(covers(b, p.lower())
                                   for b in boundary_paths(body))]
        if hit:
            problems.append(
                f"{', '.join(hit)} may write `{p}`, which the project's "
                f"ruler is made of. It stands still while a goal is "
                f"measured with it: name the files the ticket changes, "
                f"without this one. A better ruler is a goal of its own, "
                f"or the user's, in [pair]")
    # 8.2.2: the output gate reads an **Output:** path literally, so a
    # `<placeholder>` in one can never exist: one RETRY plus one replan
    # (journal/from-taujudgeexp-retro-20261110.md, problem 7). Only a
    # path the ticket's own Boundary reaches is checked, like the gate.
    for tid, _title, body, _done in tickets(plan_text):
        bnd = boundary_paths(body)
        # 8.2.3: the hook admits nothing but logs/ for a ticket with no
        # Boundary (it used to admit everything). Refused here, before
        # a Generator is bought to find that out on its first write.
        if not bnd:
            problems.append(
                f"{tid} has no **Boundary:**. Without one its Generator "
                f"may write nothing but logs/: name the files it "
                f"touches, or write `none` for a ticket that touches "
                f"none.")
        # 8.2.4: an entry is a path. A Planner wrote a sentence after
        # the path (and named, in it, two files the ticket must NOT
        # touch); nothing matched and the Generator's only Write was
        # denied (toy run on the 8.2.4 head, 2026-11-10). Refused, not
        # interpreted: reading names out of prose would admit exactly
        # the files such a sentence excludes.
        # preview.13: an entry is a file or a directory, read literally
        # by the hook. `lr-{0.003,0.01}.log` was split on its commas into
        # entries `0.01`, ... which the output gate then looked for as
        # files: a RETRY after a 26-minute trial, an adjudication and a
        # replan (8413 experiment toy). A glob covers nothing either.
        wild = [e for e in bnd if re.search(r"[*?{}]", e)]
        if wild:
            problems.append(
                f"{tid}: Boundary entry `{wild[0][:60]}` is a glob or a "
                f"brace expansion. An entry is one file or one directory, "
                f"read literally and split on commas: name each path, or "
                f"the directory that holds them.")
        prose = [e for e in bnd if re.search(r"\s", e)]
        if prose and not boundary_is_none(body):
            problems.append(
                f"{tid}: Boundary entry `{prose[0][:60]}` is not a path. "
                f"List files and directories only, comma-separated; a "
                f"remark belongs in the Spec.")
        for tok in field(body, "Output").split():
            tok = tok.strip("`'\".,;:()").replace("\\", "/")
            m = PLACEHOLDER.search(tok)
            if m and any(covers(b, tok[:m.start()].lower()) for b in bnd):
                problems.append(
                    f"{tid} names the Output `{tok}`. The output gate "
                    f"reads the path as written, and `{m.group(0)}` is "
                    f"not a file: write the concrete paths, or a glob "
                    f"(`*`) the run's files will match.")
    # 8.1.21: the Overview is the one section every Generator reads. In
    # opd-pipe it grew 39 -> 1,657 lines over 24 commits (none shorter)
    # and two sampled Generators skipped it for `sed -n 5866,6100p`
    # (journal/from-opd-pipe-retro-20261025.md, problem 4). A cap is
    # rule-bound, so it is decided here, before a review is bought.
    arch = ROOT / "Architecture.md"
    if arch.exists():
        n = overview_lines(arch.read_text(errors="ignore"))
        if n > OVERVIEW_MAX_LINES:
            problems.append(
                f"Architecture.md `## Overview` is {n} non-blank lines "
                f"(cap {OVERVIEW_MAX_LINES}). It is the one section every "
                f"Generator reads; mode-build sizes it at 20-30 lines. "
                f"Rewrite it as a standalone summary of the system as it "
                f"is now: delete what is superseded (git keeps it), and "
                f"leave component detail to its own section.")
    problems += core_doc_growth()
    return problems


# 8.2.6: word caps for the core files a Planner writes, set above the
# largest of eleven fresh deployments on the maintainer's machine
# (2026-12-01: Architecture 1,198-5,533 words with one build at 16,870,
# README <= 1,083, nested CLAUDE.md <= 248). The long-running ones had
# reached 26,334-74,068 (Architecture), 6,412 (README) and 8,992
# (nested), growing by a section per loop.
CORE_CAPS = {"Architecture.md": 20000, "README.md": 3000}
NESTED_CLAUDE_CAP = 1500
CONCEPT_CAP = 2500


def words(text: str) -> int:
    return len(text.split())


def core_doc_growth() -> list:
    """A core file over its cap may only shrink in a plan phase.

    8.2.6. The Overview cap (8.1.21) held -- tauJudgeExp-loop's stayed
    at 32-39 lines -- while the rest of Architecture.md went from 993
    to 64,836 words in 14 days, one section per loop; PB's reached
    2.0 MB and its nested CLAUDE.md 211 KB, loaded by every session that
    reads its directory (journal/from-pinchbench-retro-20261201.md,
    problem 1). "Kept short" was prose; this is the ratchet. The base is
    HEAD: the plan phase's edits are uncommitted until its gate clears,
    and a replan commits `wip(loop):` before planning. Nothing is
    refused until the Planner grows a file that is already over.
    """
    paths = list(CORE_CAPS)
    paths += [p for p in sh("git ls-files -co --exclude-standard -- "
                            "'*CLAUDE.md'").stdout.split()
              if p != "CLAUDE.md" and not p.startswith(".claude/")]
    out = []
    for rel in paths:
        p = ROOT / rel
        if not p.is_file():
            continue
        cap = CORE_CAPS.get(rel, NESTED_CLAUDE_CAP)
        now = words(p.read_text(errors="ignore"))
        if now <= cap:
            continue
        r = sh(f"git show HEAD:{shlex.quote(rel)}")
        base = words(r.stdout) if r.returncode == 0 else 0
        if now > base:
            out.append(
                f"{rel} is {now:,} words, over its cap of {cap:,}, and "
                f"this plan grew it from {base:,}. A core file over its "
                f"cap may only shrink: delete what this plan supersedes "
                f"(git keeps it), and put what only this loop needs in "
                f"Plan.md (mode-modify Step 2).")
    return out


def concept_oversize() -> str:
    """Concept.md is written between loops (status, budgets), where no
    plan gate sees it, so it is a warning on the gate banner, not a
    refusal (journal/from-pinchbench-retro-20261201.md: regrown 23 % in
    36 h after a slimming, by six `docs(Concept): status` commits)."""
    p = ROOT / "Concept.md"
    n = words(p.read_text(errors="ignore")) if p.is_file() else 0
    if n <= CONCEPT_CAP:
        return ""
    msg = (f"Concept.md is {n:,} words (cap {CONCEPT_CAP:,}): it holds "
           f"vision, scope and principles; status belongs in "
           f"docs/status.md (governance.md section 5).")
    event("core_doc_oversize", detail=msg)
    return "\n" + msg


# ---------- the owner's design and views (8.4.0-preview.9) --------------
#
# twaiOcrV2's second goal (2026-12-05..08): the owner's decisions about
# HOW had no home, so they went into a frozen Goal.md as 72 criteria and
# into Findings.md as 29 dated entries; nothing showed the owner the
# pipeline as it stood, and after 15 experiments no converted page had
# reached them. Three things, all for the person:
#   Design.md            the owner's file: what the system does NOW, one
#                        row per component. Read-only to every session.
#   scripts/example.sh   the project's: one input, end to end, on data
#                        every role may read, writing views/example.html.
#   views/status.html    the driver's: the design and what of it is
#                        built, the example, the experiments, Findings.
# The driver never writes Design.md. What is BUILT is its own mark
# (journal/design.json), keyed by the row's text: an edited row is
# "not built yet" again without anyone clearing anything.

DESIGN_STATUSES = ("open", "decided", "deferred")
DESIGN_CAP = 1200
CJK = re.compile(r"[㐀-鿿豈-﫿]")
EXAMPLE_CMD = "scripts/example.sh"
EXAMPLE_VIEW = "views/example.html"
STATUS_VIEW = "views/status.html"
EXAMPLE_TIMEOUT = 600


def design_size(text: str) -> int:
    """Words, with every CJK character counting one: whitespace alone
    reads a page of Chinese as a dozen words."""
    return len(CJK.findall(text)) + words(CJK.sub(" ", text))


def design_rows(text: str = None) -> list:
    """The rows of Design.md's table -- the first whose header row starts
    with `Component` -- as dicts keyed by the lowercased header."""
    if text is None:
        try:
            text = (ROOT / "Design.md").read_text(errors="ignore")
        except OSError:
            return []
    rows, cols = [], None
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            if cols:
                break
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if cols is None:
            if cells and cells[0].lower() == "component":
                cols = [c.lower() for c in cells]
        elif not all(set(c) <= set("-: ") for c in cells):
            rows.append(dict(zip(cols, cells)))
    return rows


def design_problems() -> list:
    """What is wrong with Design.md; [] for none or no file (a project
    may not have one yet)."""
    p = ROOT / "Design.md"
    if not p.is_file():
        return []
    text = p.read_text(errors="ignore")
    out, seen = [], set()
    n = design_size(text)
    if n > DESIGN_CAP:
        out.append(f"it is {n:,} words (a CJK character counts one), over "
                   f"its cap of {DESIGN_CAP:,}: first delete, with the "
                   f"user, the rows that no longer hold (git keeps them), "
                   f"then shorten; the reasons live in Findings.md")
    rows = design_rows(text)
    if not rows:
        out.append("no table whose header row is `| Component | Now | Why "
                   "| Status |`")
    for r in rows:
        name = r.get("component", "")
        if not name or not r.get("now"):
            out.append(f"a row lacks its Component or Now cell: {r}")
        if r.get("status", "").lower() not in DESIGN_STATUSES:
            out.append(f"row '{name}': status {r.get('status')!r} is not "
                       f"one of {' | '.join(DESIGN_STATUSES)} (the driver "
                       f"marks what is built)")
        if name.lower() in seen:
            out.append(f"two rows are named '{name}'")
        seen.add(name.lower())
    return out


def design_marks() -> Path:
    return ROOT / "journal" / "design.json"


def design_hash(row: dict) -> str:
    return hashlib.sha256(
        " ".join(row.get("now", "").split()).encode()).hexdigest()[:16]


def design_state() -> list:
    """Design.md's rows, each with `built`: the close-out's mark while the
    row is `decided` and still says what was built, else None."""
    marks = load(design_marks(), {}) or {}
    out = []
    for r in design_rows():
        r = dict(r, status=r.get("status", "").lower())
        m = marks.get(r.get("component", "").lower())
        r["built"] = m if (isinstance(m, dict) and r["status"] == "decided"
                           and m.get("hash") == design_hash(r)) else None
        out.append(r)
    return out


def design_pending() -> list:
    return [r for r in design_state()
            if r["status"] == "decided" and not r["built"]]


def apply_design(marks, record: str) -> list:
    """Record the rows a close-out showed built; returns their names. A
    mark needs a `decided` row of that name and its evidence."""
    if not isinstance(marks, list):
        return []
    rows = {r["component"].lower(): r for r in design_pending()}
    store, done = load(design_marks(), {}) or {}, []
    for m in marks:
        if not isinstance(m, dict):
            continue
        name = str(m.get("component", "")).strip().lower()
        ev = " ".join(str(m.get("evidence", "")).split())[:300]
        if name in rows and ev:
            store[name] = {"hash": design_hash(rows[name]), "evidence": ev,
                           "record": record, "date": now()[:10]}
            done.append(rows[name]["component"])
    if done:
        design_marks().parent.mkdir(parents=True, exist_ok=True)
        save(design_marks(), store)
    return done


def design_prompt() -> str:
    """What the close-out is asked about Design.md, or nothing."""
    pend = design_pending()
    if not pend:
        return ""
    return ("\nDesign.md rows decided and not built yet:\n"
            # preview.14: the whole row. Cut at 200 characters, a row
            # ending "1／16／128" reached the audit as "1／16／1"
            # (journal/retro-20261210.md 9.2); Design.md is one page.
            + "\n".join(f"  - {r['component']}: {r['now']}"
                        for r in pend)
            + '\nFor each one this tree NOW does -- you ran or read the '
              'evidence -- add to verdict.json "design": [{"component": '
              '"<its name>", "evidence": "<the path or command that shows '
              'it>"}]. Leave out a row you did not check.')


def run_example() -> dict:
    """Run the project's example and say how it went: {status: ok |
    failed | missing, detail, at}. It is one input going through the
    system end to end, and it must leave views/example.html."""
    if not (ROOT / EXAMPLE_CMD).is_file():
        return {"status": "missing", "at": now(),
                "detail": f"no {EXAMPLE_CMD}: nothing shows the owner one "
                          f"input going through the system"}
    limit = project_cfg().get("example_timeout_s", EXAMPLE_TIMEOUT)
    log = ROOT / "logs" / "example.log"
    log.parent.mkdir(exist_ok=True)
    t0 = time.time()
    with open(log, "w") as fh:
        proc = subprocess.Popen(["bash", EXAMPLE_CMD], cwd=ROOT, stdout=fh,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            code = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = None
    view = ROOT / EXAMPLE_VIEW
    if code is None:
        why = f"ran past {limit:.0f} s and was killed"
    elif code != 0:
        why = f"exited {code}{_tail(log.read_text(errors='ignore'), 300)}"
    elif not view.is_file() or view.stat().st_mtime < t0 - 1:
        why = f"exited 0 and did not write {EXAMPLE_VIEW}"
    else:
        return {"status": "ok", "at": now(),
                "detail": f"{EXAMPLE_CMD} ran in {time.time() - t0:.0f} s"}
    return {"status": "failed", "at": now(),
            "detail": f"{EXAMPLE_CMD} {why} (logs/example.log)"}


def status_view_data(g: dict, gs: dict, example: dict) -> dict:
    b = g.get("budgets") or {}
    exps = gs.get("experiments", [])
    waiting = ""
    if gs.get("phase") == "awaiting_signoff":
        waiting = (f"Waiting for you: read {gs.get('packet')}, then "
                   f"loop.py signoff accept|caveats|reject \"<your words>\"")
    elif gs.get("phase") == "redirected":
        waiting = ("Waiting for you: the direction needs you -- "
                   + str((gs.get("redirect") or {}).get("question", "?")))
    f = findings_read()
    dated = [(m.group(1) if (m := re.search(r"(\d{4}-\d{2}-\d{2})", rest))
              else "", n, i, rest)
             for n, (i, rest) in enumerate(
                 x for k, _, _ in FINDINGS_SECTIONS if k != "history"
                 for x in f[k])]
    return {
        "title": gs.get("goal") or g.get("goal") or ROOT.name,
        "framework": framework_label(), "generated": now(),
        "ruler": ruler_view(g),
        "goal": {"waiting": waiting, "facts": [
            ("phase", gs.get("phase", "?")),
            ("spent / max_usd", f"${gs.get('spent_usd', 0.0):.2f} / "
                                f"{b.get('max_usd', '-')}"),
            ("experiments", f"{len(exps)} / "
                            f"{b.get('max_experiments', '-')}")]}
        if gs else {},
        "design": design_state(), "design_problems": design_problems(),
        "design_missing": not (ROOT / "Design.md").is_file(),
        "example": dict(example, href="example.html",
                        page=(ROOT / EXAMPLE_VIEW).is_file()),
        "experiments": exps,
        "queue": [r["text"] + (f" ({queue_tag(r)[2:]})" if queue_tag(r)
                               else "") for r in queue_read()],
        "findings": {
            "counts": [(t, len(f[k])) for k, t, _ in FINDINGS_SECTIONS
                       if k != "history"],
            "recent": [(i, rest) for _, _, i, rest in
                       sorted(dated, reverse=True)[:8]]}}


def ruler_view(g: dict) -> dict:
    """The page's first lines: what the goal moves, the ruler, its rows."""
    r = ruler_cfg()
    b = ruler.board(r, ROOT) if r else {}
    return {"moves": moves_line(g) if g else "", "line": ruler_line(),
            "set": bool(r), "main": r.get("main", ""),
            "marks": [(k, b[k]["value"], b[k]["what"]) for k in
                      ("simplest", "best", "ceiling") if b.get(k)],
            "rows": b.get("rows", [])[-12:][::-1]}


def write_views(g: dict, gs: dict, run: bool = True) -> dict:
    """Refresh what the owner looks at: run the example (unless `run` is
    off) and rewrite the status page. Returns the example's state."""
    if run:
        ex = run_example()
        event(f"example_{ex['status']}", detail=ex["detail"])
    else:
        ex = dict(gs.get("example") or {
            "status": "skipped", "detail": "not run by this command"})
    out = ROOT / STATUS_VIEW
    out.parent.mkdir(exist_ok=True)
    # `loop.py view` also runs where no driver has ensured .gitignore
    # (the primary tree): the directory ignores itself.
    ignore = out.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
    out.write_text(views.status_html(status_view_data(g, gs, ex)))
    return ex


def owner_lines(gs: dict) -> str:
    """What the Strategist is told about the owner's design and example."""
    out = []
    if (ROOT / "Design.md").is_file():
        pend = design_pending()
        out.append(
            "Design.md is the owner's decided design: a `decided` row binds "
            "every experiment, an `open` row is what an experiment may "
            "answer, a `deferred` row is not for this goal."
            + (" Decided and not built yet: " + "; ".join(
                f"{r['component']} ({r['now'][:120]})" for r in pend) + "."
               if pend else ""))
    ex = gs.get("example") or {}
    status = ex.get("status") if (ROOT / EXAMPLE_CMD).is_file() else "missing"
    if status in ("missing", "failed"):
        out.append(
            f"The owner's example is {status}"
            + (f" ({ex['detail'][:200]})" if status == "failed" else "")
            + f": the next experiment that builds or changes the system "
              f"delivers `{EXAMPLE_CMD}` -- one input end to end on data "
              f"every role may read, writing `{EXAMPLE_VIEW}` "
              f"(skills/example-view/SKILL.md).")
    return "\n\n" + "\n".join(out) if out else ""


# ---------- gate 5: evidence that predates the loop --------------------

def evidence_gate(cfg: dict) -> None:
    """Nothing may already exist at a path a criterion reads its number
    from. Runs once, on a FRESH loop, before the Planner.

    v8.1.12, from journal/from-aibench-retro-20260818.md failure class 2.
    check_criteria() reads a file; it cannot read a RUN. So a criterion
    pointed at a path that survives across loops -- `results/<bench>/
    latest.json`, `results/test-summary.json` -- reads the previous
    loop's number as this loop's result. Loop 5 sat at its plan gate
    with four criteria already green off loop 4's committed records,
    which carried the very harness pin that loop existed to replace.

    criteria_due() is the runtime net for evidence a later ticket owes.
    This is the cheaper half: it fires before a model is dispatched, for
    $0, and the fix it forces -- a path only this loop can write -- makes
    the whole class impossible rather than merely detected. Skipped on
    resume, where the evidence on disk is the loop's own.
    """
    stale, seen = [], set()
    for src in [str(c.get("source", "")) for c in cfg.get("criteria", [])] \
            + [str(cfg.get("score") or ""), score_file(cfg)]:
        if src and src not in seen and (ROOT / src).exists():
            seen.add(src)
            stale.append(src)
    if not stale:
        return
    event("evidence_predates_loop", detail=", ".join(stale))
    die("Criteria read their numbers from files that ALREADY EXIST:\n"
        + "".join(f"  - {x}\n" for x in stale)
        + "Nothing has been planned and nothing has been spent. Whatever "
          "is in those\n"
          "files right now will be read as this loop's result -- and a "
          "criterion that\n"
          "is green before the work starts cannot be earned by it. "
          "Either:\n"
          "  * point each criterion at a path only THIS loop can write "
          "(put the loop's\n"
          "    id in it; a `latest.json` style pointer can never satisfy "
          "this), or\n"
          "  * remove the stale evidence and re-run.\n"
          "Resuming an existing loop skips this check -- there, the "
          "evidence is its own.")


# ---------- budgets ----------------------------------------------------

def wall_hours(st: dict, live: bool = True) -> float:
    """Hours the DRIVER has been running, not hours on the calendar.

    v8.1.7. `max_wall_hours` used to be `(now - started_epoch)/3600`,
    which bills the loop for time it was not alive: the 2026-07-31 toy
    run sat 3.6h at the plan gate with the driver process dead, and the
    first budget check after the approval landed escalated
    `budget exhausted: max_wall_hours` before one ticket ran, with $0
    spent since resume. That contradicts the gate's own design --
    loop-protocol.md calls gates event-driven and pitches approving from
    your phone, i.e. with no SLA, so an overnight approval was
    GUARANTEED to escalate on resume
    (journal/retro-20260731-toy-816.md, problem 1).

    The clock therefore runs only while this process is working:
    `run_hours` accumulates closed segments, `run_epoch` opens the
    current one, and a gate that waits for a human stops the driver,
    so the segment closes with it. `max_usd` never needed this -- spend does not accrue
    while idle -- and `started_epoch` is kept for the calendar age
    `status` reports next to the start time.

    Pass `live=False` for a segment whose driver is NOT running: the
    open segment is then closed at the last event on disk -- the last
    moment the driver can be PROVEN to have been alive -- instead of at
    `now`. A finished loop left on disk would otherwise report a runtime
    that grows with the calendar, which is the very reading this
    function exists to remove.
    """
    h = st.get("run_hours", 0.0)
    if st.get("run_epoch"):
        end = time.time() if live else max(
            st["run_epoch"],
            EVENTS.stat().st_mtime if EVENTS.exists() else 0.0)
        h += max(0.0, (end - st["run_epoch"]) / 3600)
    return h


def clock_start(st: dict) -> None:
    """Open a runtime segment (driver start, or a cleared gate).

    A previous run that DIED left `run_epoch` open; it is closed at that
    run's last event, never at now -- crediting the crash gap to the
    loop would re-introduce exactly the bug this exists to fix.
    """
    st["run_hours"] = wall_hours(st, live=False)
    st["run_epoch"] = time.time()
    save(state_file(st), st)


def clock_stop(st: dict) -> None:
    """Close the current runtime segment. Idempotent."""
    if st.get("run_epoch"):
        st["run_hours"] = wall_hours(st)
        st["run_epoch"] = None
        save(state_file(st), st)


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


# 8.2.4: what an ESCALATE is about, when the Evaluator says. `result` is
# the outcome Goal.md pre-registered a stop on -- 8 of 10 escalations in
# one deployment (journal/from-opd-pipe-retro-20261025.md) -- and it
# paged a human exactly like a fault. Recorded on the event and counted
# in the journal; nothing is routed on it.
ESCALATION_KINDS = ("result", "defect", "infrastructure", "budget")


def escalation_kind(v: dict) -> dict:
    kind = v.get("escalation_kind")
    return {"escalation": kind} if kind in ESCALATION_KINDS else {}


def budget_exceeded(st: dict, cfg: dict) -> str:
    b = cfg.get("budgets", {})
    if st.get("iteration", 0) >= b.get("max_iterations", 20):
        return "max_iterations"
    if st.get("replans", 0) > b.get("max_replans", 3):
        return "max_replans"
    if wall_hours(st) >= b.get("max_wall_hours", 48):
        return "max_wall_hours"
    # v8.1.16: `max_gpu_hours: 0` means "no GPU budget", not "breached
    # before the first tick" -- `0.0 >= 0` escalated the OpenRouter
    # smoke loop during its contract review, $11.40 before the gate,
    # with nothing built (journal/from-aibench-retro-20260902.md,
    # problem 5). A cap of zero is no cap.
    gpu_cap = b.get("max_gpu_hours", 1e9)
    if gpu_cap > 0 and st.get("gpu_hours", 0.0) >= gpu_cap:
        return "max_gpu_hours"
    # v8.1: spend was metered since 8.0 but never enforced.
    if st.get("spent_usd", 0.0) >= b.get("max_usd", 1e9):
        return "max_usd"
    return ""


# ---------- gates ------------------------------------------------------



def pause_flag() -> Path:
    return APPROVALS / "pause-after"


# preview.12: the owner's two ways in while a goal runs. twaiOcrV2's
# second goal: 29 decisions reached the Strategist as Findings entries it
# weighed with 191 others, and the only way to end an experiment was to
# cut its max_wall_hours to 1, which killed a healthy trial at 3 h 40.
def end_flag() -> Path:
    return APPROVALS / "end-experiment"


def end_check() -> None:
    """`loop.py end-experiment`: the owner ends the running experiment.
    Called where nothing is half-written -- between sessions, between
    tickets, at each trial poll; a running trial is stopped by the
    caller's guard, with its grace. The close-out files what it had."""
    try:
        why = end_flag().read_text().strip()
    except OSError:
        return
    event("escalate", detail=f"ended by the owner: {why}", by="user",
          escalation="owner")
    sys.exit(1)


def queue_file() -> Path:
    return ROOT / "next.jsonl"


def queue_read() -> list:
    try:
        rows = [json.loads(l) for l in
                queue_file().read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("text")]


def queue_write(rows: list) -> None:
    if rows:
        queue_file().write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    else:
        queue_file().unlink(missing_ok=True)


def queue_tag(r: dict) -> str:
    """`, change, $5` for a queued step that is not a question."""
    return (f", {r['kind']}" if r.get("kind") in OWNER_KINDS else "") + (
        f", ${r['usd']:g}" if is_number(r.get("usd")) else "")


def owner_step(step: dict) -> str:
    """What the Strategist is told when the owner set the next step."""
    return ("\n\nTHE OWNER HAS SET THE NEXT STEP. It is not yours to "
            f"choose another:\n  {step['text']}\nWrite Experiment.md for "
            "exactly this step: the question it answers (\"new\" with a "
            "\"question\" if no Open entry is it), what each outcome "
            "means, its criteria. Do not write strategy.json. If it cannot "
            "be done as said, write the nearest experiment that can, and "
            "say in the direction section what differs and why.")


# ---------- units of three kinds (preview.13) ---------------------------
#
# twaiOcrV2's second goal: every piece of work was an experiment. The
# owner had decided "a judge after recognition" and "convert every PDF
# with the pipeline as it is", and each still bought a Strategist to
# choose it, outcomes to pre-register and a review to read its contract
# ($20-64 and 1.5-12 h a decision). A QUESTION is what the loop was
# built for. A CHANGE is what the owner decided the system does; a RUN
# is the system as it is, run on what they name. Neither asks anything,
# so neither has a Strategist or a contract review: the driver writes
# Experiment.md from the owner's words, Plan.md opens with the
# `## Contract` block (the only contract the unit has), the
# deterministic gate reads it, and the audit comes at the end. Only the
# owner starts one (`loop.py next --change | --run`): no session chooses
# to skip its own review.

OWNER_KINDS = ("change", "run")
UNIT_TYPE = {"change": "modify", "run": "experiment"}
PLAN_KEYS = ("criteria", "preflight", "evaluation_cadence", "monitor",
             "design", "score")
UNIT_DONE = {
    "change": "It is the owner's decision, not a question: nothing is "
              "pre-registered and no review reads the plan. It is done "
              "when its tickets pass, one closing audit of the whole diff "
              "passes, and the example still runs.",
    "run": "It runs the system as it is on what the owner named: no "
           "tracked file changes. It is done when its outputs are on "
           "disk, the values it reports are there, and the closing audit "
           "shows this tree produced them. Whether the outputs are GOOD "
           "is the owner's to judge, on the samples the close-out names."}


def unit_kind(cfg) -> str:
    k = cfg.get("kind") if isinstance(cfg, dict) else None
    return k if k in OWNER_KINDS else "question"


def write_owner_unit(g: dict, gs: dict, step: dict) -> None:
    """Experiment.md for the owner's change or run, written by the driver:
    their words, the unit's kind, and a budget -- theirs (`--usd=`), or
    what the goal has left. The Planner's Contract block fills the rest
    in at the plan gate (compile_unit)."""
    kind, text = step["kind"], " ".join(str(step["text"]).split())
    left = round((g.get("budgets") or {}).get("max_usd", 0)
                 - gs.get("spent_usd", 0.0), 2)
    usd = step.get("usd")
    title = f"{kind}: {text}"
    title = title if len(title) <= 90 else title[:89] + "…"
    contract = {"goal": title, "kind": kind, "type": UNIT_TYPE[kind],
                "words": text, "criteria": [],
                "budgets": {"max_usd": min(usd, left) if is_number(usd)
                            and usd > 0 else left, "max_replans": 1}}
    EXPERIMENT.write_text(
        f"# {title}\n\n{DIRECTION_HEADING}\n\nThe owner set this {kind} "
        f"(`loop.py next --{kind}`), in their words:\n\n> {text}\n\n"
        f"{UNIT_DONE[kind]}\n\n## Contract\n```json\n"
        + json.dumps(contract, indent=2, ensure_ascii=False) + "\n```\n")


def plan_contract(text: str, kind: str) -> tuple:
    """(the fields Plan.md's `## Contract` block sets, what is wrong with
    it). The block is the Planner's half of a change's or a run's
    contract; the owner's words, the budgets and the models are not its
    to set."""
    m = CONTRACT_BLOCK.search(text)
    if not m:
        return {}, [f"Plan.md opens with a `## Contract` section holding "
                    f"one ```json block: the only contract the owner's "
                    f"{kind} has (keys: {', '.join(PLAN_KEYS)})"]
    try:
        d = json.loads(m.group(1))
    except ValueError as exc:
        return {}, [f"Plan.md's Contract block is not valid JSON ({exc})"]
    if not isinstance(d, dict):
        return {}, ["Plan.md's Contract block must be a JSON object"]
    extra = sorted(set(d) - set(PLAN_KEYS))
    if extra:
        return {}, [f"Plan.md's Contract sets {', '.join(extra)}: the "
                    f"owner's words, the budgets and the models are not "
                    f"the plan's to set. Its keys are "
                    f"{', '.join(PLAN_KEYS)}"]
    return d, []


def unit_problems(cfg: dict, text: str, fresh: bool,
                  base: str = "") -> list:
    """What the deterministic gate holds the owner's change or run to,
    beyond plan_problems(). `cfg` already carries the plan's Contract.
    `base` is the commit the unit began at: a run may rewrite what it
    wrote itself. (The first live run's replan was refused three times
    for naming its own outputs, which its first ticket's commit had
    made tracked files -- 8413 experiment toy.)"""
    kind, out = unit_kind(cfg), []
    out += contract_problems(cfg) + criteria_shape_problems(cfg)
    if fresh:       # as evidence_gate(), which ran before there were any
        taken = sorted({src for src in contract_sources(cfg)
                        + [score_file(cfg)[:-5]]
                        if src and (ROOT / src).exists()})
        if taken:
            out.append("criteria sources already exist: " + ", ".join(taken)
                       + " -- name paths only this " + kind + " writes")
    names = cfg.get("design")
    if kind == "change":
        rows = {r.get("component", "").lower(): r for r in design_rows()}
        if not isinstance(names, list) or not all(
                isinstance(x, str) and x.strip() for x in names):
            out.append('Contract `design`: the Component of each Design.md '
                       'row this change builds or alters, as a list ([] '
                       'when it touches none)')
        else:
            for x in names:
                r = rows.get(x.strip().lower())
                if r is None:
                    out.append(f"Contract `design` names '{x}', which is "
                               f"no row of Design.md (its rows: "
                               f"{', '.join(v.get('component', '') for v in rows.values()) or 'none'})"
                               f". A new component is the owner's to add "
                               f"there; say so in Plan.md and plan without "
                               f"it")
                elif r.get("status", "").lower() == "deferred":
                    out.append(f"Contract `design` names '{x}', a row the "
                               f"owner DEFERRED: a change does not build "
                               f"it")
    else:
        if names is not None:
            out.append("Contract `design` belongs to a change: a run "
                       "builds nothing")
        tix = list(tickets(text))
        if not any(field(b, "Trial").strip() for _i, _t, b, _d in tix):
            out.append("a run has a ticket with a `**Trial:**` the driver "
                       "launches (experiment-ticket format): none here "
                       "has one")
        tracked = [f.lower() for f in sh(
            f"git ls-tree -r --name-only {shlex.quote(base)}" if base
            else "git ls-files").stdout.splitlines()]
        for tid, _t, body, _d in tix:
            for e in boundary_paths(body):
                hit = next((f for f in tracked if covers(e, f)), None)
                if hit and not boundary_is_none(body):
                    out.append(
                        f"{tid}: Boundary `{e}` reaches the tracked file "
                        f"`{hit}`. A run changes no tracked file: name the "
                        f"NEW paths it writes. If the system must change "
                        f"first, say so in Plan.md -- that is a change "
                        f"(`loop.py next --change`), not this run")
                    break
    return out


def compile_unit(fields: dict) -> None:
    """Experiment.md's Contract = what the driver wrote from the owner's
    words + the fields the plan's Contract block sets. Idempotent: a
    replan's block replaces the last one's fields."""
    text = EXPERIMENT.read_text()
    m = CONTRACT_BLOCK.search(text)
    d = json.loads(m.group(1))
    for k in PLAN_KEYS:
        d.pop(k, None)
    d.update(fields)
    d.setdefault("criteria", [])
    EXPERIMENT.write_text(
        text[:m.start(1)] + json.dumps(d, indent=2, ensure_ascii=False)
        + "\n" + text[m.end(1):])


def gate_fixes(st: dict, check) -> None:
    """The deterministic plan gate. `check()` returns what is wrong; the
    Planner fixes exactly that, MAX_GATE_FIXES times, and none of it
    costs a review round (preview.11). Then the experiment ends."""
    fixes = 0
    while True:
        problems = check()
        if not problems:
            return
        why = ("deterministic plan gate (evidence ownership, Overview "
               "size): " + "; ".join(problems))
        event("plan_rejected", detail=why)
        if fixes == MAX_GATE_FIXES:
            event("escalate", detail=(
                f"the plan still fails the deterministic plan gate "
                f"after {fixes} fixes -- {why}"))
            sys.exit(1)
        fixes += 1
        claude(st, "planner",
               "A deterministic gate rejected the plan before any "
               "review was paid for. Fix exactly these:\n- "
               + "\n- ".join(problems) + "\n\nChange nothing else "
               "unless the fix requires it.")


def phase_owner_gate(cfg: dict, st: dict) -> None:
    """The plan gate of the owner's change or run: the deterministic gate
    alone. It reads the plan's Contract block into the contract, holds
    the plan to its kind, and buys no review."""
    end_check()
    reload_budgets(cfg)
    hard = budget_exceeded(st, cfg)
    if hard:
        event("escalate", detail=f"budget exhausted before the plan gate: "
                                 f"{hard} -- stopping with nothing built")
        sys.exit(1)
    kind, plan = unit_kind(cfg), ROOT / "Plan.md"
    fresh = not st.get("replans")
    got = {}

    def check() -> list:
        text = plan.read_text() if plan.exists() else ""
        fields, problems = plan_contract(text, kind)
        if problems:
            return problems
        trial = dict(cfg)
        for k in PLAN_KEYS:
            trial.pop(k, None)
        trial.update(fields)
        trial.setdefault("criteria", [])
        if isinstance(trial.get("criteria"), list):
            trial["criteria"] = [norm_criterion(c) for c in trial["criteria"]]
        problems = unit_problems(trial, text, fresh, st.get("base", ""))
        if not problems:
            problems = plan_problems(trial, text)
        if not problems:
            got.update(fields=fields, cfg=trial)
        return problems

    gate_fixes(st, check)
    compile_unit(got["fields"])
    for k in PLAN_KEYS:
        cfg.pop(k, None)
    cfg.update({k: got["cfg"][k] for k in PLAN_KEYS if k in got["cfg"]})
    if cfg.get("preflight") and fresh:
        preflight(cfg)
    n = len([c for c in cfg["criteria"] if "reports" not in c])
    st["contract"] = (f"no review -- the owner's {kind}: the deterministic "
                      f"gate passed ({n} bar(s) from Plan.md's Contract)")
    event("plan_gate_ok", detail=st["contract"])
    st["phase"] = "gate"
    save(STATE, st)


def review_plan(cfg: dict, st: dict) -> None:
    """What stands between a plan and its tickets: a contract review for
    a question, the deterministic gate alone for the owner's change or
    run."""
    if unit_kind(cfg) == "question":
        phase_contract_review(cfg, st)
    else:
        phase_owner_gate(cfg, st)


def pause_requested() -> str:
    """The ticket `loop.py pause-after` named, or "".

    8.1.21: a flag FILE, like approve's. The running driver holds its own
    copy of loop-state.json and rewrites it on every save(), so a key
    written into the file from outside was gone before the ticket
    boundary read it -- opd-pipe e007-l2b requested the pause at the plan
    gate and the driver ran straight through Phase 2, Step 2
    (journal/from-opd-pipe-retro-20261025.md, problem 9).
    """
    try:
        return pause_flag().read_text().strip()
    except OSError:
        return ""


# Case-SENSITIVE and the label must be followed by a colon: the first
# live run (toy, 2026-10-25) matched the Evaluator's own prose heading
# "**Open assumptions.** Read all 5 ..." and raised the event on a
# review that had found none.
CARRY_MAX = 20


def absorb_carry(st: dict, v: dict, source: str) -> None:
    """Keep the Evaluator's non-blocking findings where the next session
    will see them.

    8.1.21: 28 of 132 verdicts in one deployment carried a Non-blocking
    line; three of them later happened exactly as written (an OOM a
    later smoke hit, a missing ensurepip a later JIT needed, bytecode
    that entered the next commit) because each later session started
    fresh and nothing handed the line forward
    (journal/from-opd-pipe-retro-20261025.md, problem 2). The Evaluator
    saw right; the loop forgot. Memory is the driver's job.

    8.2.6: the list only ever grew. Nothing removed a finding a later
    audit had resolved, and audits re-wrote the findings they were
    handed: 20-38 % of the carry lines in three tauJudgeExp-loop loops
    repeated one already carried, so the cap evicted live guidance --
    37 evictions in five ifw loops took a contract review's instructions
    for later tickets (journal/from-ifw-retro-20261201.md, problem 2).
    Now each item has an id; a verdict's `resolved` ids leave the list
    (`carry_resolved`, so a wrong one is visible); a line that repeats a
    carried one is dropped; `backlog` lines -- findings no remaining
    Boundary can act on -- are kept for the close-out (Findings.md)
    instead of riding every dispatch, and so is anything evicted.
    """
    items = list(st.get("carry") or [])
    seq = st.get("carry_seq", 0)
    for i in items:                          # a state from before 8.2.6
        if "id" not in i:
            seq += 1
            i["id"] = f"c{seq}"
    done = {str(x).strip() for x in (v.get("resolved") or [])}
    # 8.2.7: a backlog line that opens with a carried id MOVES it. The
    # first live audit wrote `c1: ...` into `backlog` three times and
    # never listed c1 in `resolved`, so c1 stayed carried and was
    # re-written by every later audit (journal/from-toy-826-20261201.md).
    # The id is the model's statement; the move is the driver's.
    done |= {m.group(1) for m in (MOVED_ID.match(str(x))
                                  for x in v.get("backlog") or []) if m}
    closed = [i for i in items if i["id"] in done]
    if closed:
        items = [i for i in items if i["id"] not in done]
        event("carry_resolved", detail=f"{source}: " + " | ".join(
            f"[{i['id']}] {i['line']}" for i in closed))
    seen = {carry_norm(i["line"]) for i in items}
    lines, repeats, filed = [], 0, []
    for x in v.get("carry") or []:
        line = str(x).strip()[:300]
        if not line:
            continue
        # 8.2.8: `backlog: ...` written as a carry line is a backlog
        # line in the wrong field (the final audit of the 8.2.8 toy run,
        # 2026-12-01): file it there, so it is not carried or reported
        # as "carried, never resolved".
        m = BACKLOG_IN_CARRY.match(line)
        if m:
            filed.append(m.group(1))
            continue
        if carry_norm(line) in seen:
            repeats += 1
            continue
        seen.add(carry_norm(line))
        lines.append(line)
    for line in lines:     # past the cap, the oldest go to the backlog
        seq += 1
        items.append({"id": f"c{seq}", "from": source, "line": line})
    st["carry_seq"] = seq
    st["carry"] = items[-CARRY_MAX:]
    if lines or repeats:
        event("carry", detail=f"{source}: " + " | ".join(lines)
              + (f" ({repeats} repeat(s) of a carried finding dropped)"
                 if repeats else ""))
    gone = items[:-CARRY_MAX]
    if gone:                 # 8.2.2: the oldest used to fall off silently
        event("carry_evicted", detail=f"{len(gone)} oldest finding(s) "
              f"moved to the backlog at the cap of {CARRY_MAX}: "
              + " | ".join(i.get("line", "") for i in gone))
    for i in gone:
        add_backlog(st, [i["line"]], i["from"])
    back = [str(x).strip()[:300] for x in v.get("backlog") or []
            if str(x).strip()] + filed
    # preview.7 (D1): a defect is not backlog. A plant that left the suite
    # green in code that writes a criterion was filed as backlog eleven
    # times in twaiOcrV2 and fixed once; it is carried instead, so a
    # later ticket must resolve it.
    defects = [l for l in back if backlog_kind(l)[0] == "defect"]
    if defects:
        for line in defects:
            seq += 1
            st["carry"].append({"id": f"c{seq}", "from": source,
                                "line": line})
        st["carry_seq"] = seq
        event("carry", detail=f"{source}: defect(s) carried, not "
                              f"backlog: " + " | ".join(defects))
    add_backlog(st, [l for l in back if l not in defects], source,
                announce=True)


MOVED_ID = re.compile(r"\W*(c\d+)\b")
BACKLOG_KINDS = ("defect", "fact", "question", "debt")
KIND = re.compile(r"\W*(?:c\d+\s*[:\-]\s*)?(defect|fact|question|debt)\s*:"
                  r"\s*(\S.*)", re.I | re.S)


def backlog_kind(line: str) -> tuple:
    """(kind, text) of a backlog line (preview.7, D1): `defect:` is
    carried, `fact:` becomes Known, `question:` Open, `debt:` stays in
    the experiment's record. An unlabelled line is debt: the record
    keeps it, and Findings stays what the project knows (twaiOcrV2:
    Open grew 8 -> 45, 24 of them code debt nobody would choose)."""
    m = KIND.match(line)
    return (m.group(1).lower(), m.group(2).strip()) if m else ("debt", line)
BACKLOG_IN_CARRY = re.compile(r"\W*backlog\s*:\s*(\S.*)", re.I | re.S)


def carry_norm(line: str) -> str:
    return " ".join(line.lower().split())


def add_backlog(st: dict, lines: list, source: str,
                announce: bool = False) -> None:
    have = {carry_norm(b["line"]) for b in st.get("backlog") or []}
    new = [l for l in lines if carry_norm(l) not in have]
    if not new:
        return
    st.setdefault("backlog", []).extend(
        {"from": source, "line": l} for l in new)
    if announce:
        event("backlog", detail=f"{source}: " + " | ".join(new))


def open_findings(st: dict) -> list:
    """What this loop leaves for a later one, as (section, line): a fact
    to Known, a question to Open, every carried finding no verdict
    resolved to Open; debt stays in the record (preview.7, D1)."""
    out = []
    for b in st.get("backlog") or []:
        kind, text = backlog_kind(b["line"])
        if kind != "debt":
            out.append(("known" if kind == "fact" else "open",
                        f"{text} ({b['from']}"
                        + ("; a defect" if kind == "defect" else "") + ")"))
    # preview.8: a carried `defect: x` reached Open label and all (U8)
    return out + [("open", f"{backlog_kind(c['line'])[1]} ({c['from']}; "
                           f"carried, never resolved)")
                  for c in st.get("carry") or []]


def carry_text(st: dict, audit: bool = False) -> str:
    items = st.get("carry") or []
    # 8.2.7: an audit sees what is already in the backlog, so it does not
    # file the same finding again -- the 8.2.6 toy's final audit
    # re-discovered a README defect the previous audit had already sent
    # there. A Generator does not see it: the backlog is not its work.
    back = (st.get("backlog") or []) if audit else []
    tail = ("\nAlready in the backlog -- do not write these again:\n"
            + "".join(f"  - {b['line'][:160]}\n" for b in back)) \
        if back else ""
    if not items:
        return "\n" + tail if tail else ""
    head = ("\n\nCarried findings -- judged non-blocking by an earlier "
            "audit and handed forward so they are not forgotten. "
            + ("For each one, state resolved / does not apply here, with "
               "evidence, and list the id of each one that is in "
               "verdict.json `resolved`; never repeat a carried line in "
               "`carry`. A resource finding (memory, disk, time, a "
               "missing system package) that a later Trial will meet is "
               "not non-blocking. To move one to `backlog`, start that "
               "backlog line with its id (`c3: ...`)."
               if audit else
               "Check each against THIS ticket; if one bites here, fix it "
               "inside your Boundary or stop and report it.") + "\n")
    return head + "".join(
        f"  - [{i.get('id', '?')}] [{i['from']}] {i['line']}\n"
        for i in items) + tail


def gpu_count(body: str) -> int:
    """`**GPUs:** N` on an experiment ticket; default 1.

    8.1.21: gpu_hours were trial wall-hours -- a 5.1 h trial on two GPUs
    was billed 5.1, so a deployment's 68.5 "GPU-hours" under-counted
    its real use and `max_gpu_hours` bounded the wrong number
    (journal/from-opd-pipe-retro-20261025.md, problem 9).
    """
    m = re.search(r"\d+", field(body, "GPUs"))
    # preview.2: `GPUs: 0` is a CPU-only trial and bills no GPU-hours
    # (the T2 toy billed 0.83 GPU-h for four CPU trials).
    return int(m.group()) if m else 1


def gpu_util():
    """The machine's mean GPU utilisation (%) right now, or None.

    8.3.2: the driver knew how long a trial held the GPU, never how hard
    it used it, so "the GPU sat idle 46 %" (docs/inbox.md 2026-10-25)
    counted only the time between trials. Mean over every GPU
    `nvidia-smi` lists; a device that reports `[N/A]` is skipped, and no
    `nvidia-smi` (a CPU-only host) is None, never an error.
    """
    if not shutil.which("nvidia-smi"):
        return None
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu",
                            "--format=csv,noheader,nounits"],
                           stdin=subprocess.DEVNULL, text=True,
                           capture_output=True, timeout=10)
        vals = [float(v) for v in r.stdout.split()
                if re.fullmatch(r"\d+(\.\d+)?", v)]
    except Exception:
        return None
    return sum(vals) / len(vals) if vals else None


OVERVIEW_MAX_LINES = 40


def overview_lines(arch_text: str) -> int:
    m = re.search(r"^## Overview[ \t]*$\n(.*?)(?=^## |\Z)", arch_text,
                  re.M | re.S)
    if not m:
        return 0
    return sum(1 for l in m.group(1).splitlines() if l.strip())


def human_gate_holds(st: dict) -> bool:
    """`"human_gate": "first-plan"` in Goal.md (preview.2): the user sees
    the FIRST experiment's plan before anything runs. A goal whose
    constraints protect something no close-out can undo -- data leaving
    the machine, money, a production system -- is not run unseen. The
    driver stops (`human_gate`, pushed); `loop.py approve` or `reject
    "<why>"`, then `start` resumes. True while the gate holds the run."""
    if goal_cfg().get("human_gate") != "first-plan" \
            or len((load(GSTATE, {}) or {}).get("experiments", [])) != 1 \
            or st.get("human_approved"):
        return False
    if st.get("human_rejected"):
        event("escalate", detail="the user rejected the first plan: "
                                 + st["human_rejected"], escalation="defect")
        st.pop("awaiting_human", None)
        save(STATE, st)
        return True
    st["awaiting_human"] = True
    save(STATE, st)
    event("human_gate",
          detail=f"the first plan is ready for you, as Goal.md asks: read "
                 f"{ROOT / 'Plan.md'} (and Evaluation.md), then `loop.py "
                 f"approve` or `loop.py reject \"<why>\"`, and `start`")
    return True


def auto_gate(st: dict, name: str) -> None:
    """The plan and replan gates, with nobody at them (8.4.0-preview, D3).

    The human's effort goes to the front discussion and the final
    evaluation, nowhere in between. What can stop a plan has stopped it
    before this line: the deterministic gate after its fixes, the
    contract review on a blocker no replan can put back (K3).
    preview.13: the gate used to end the experiment on any review that
    did not say OK, so preview.11's "an open blocker rides as carry and
    the experiment runs" ended it HERE instead (never run live: every
    toy review passed in round 1). It also ended it on a `CRITERIA
    CONCERN:` / `OPEN ASSUMPTION:` line in Evaluation.md -- a second way
    to block, outside K1-K5, that no round could clear; such a defect is
    a blocker under its check now, or carry.
    """
    event("approved", gate=name,
          detail=f"gate {name} cleared itself: "
                 f"{str(st.get('contract', ''))[:300]}")


STALL_MIN = re.compile(r"stall_min\s*[:=]\s*(\d+)", re.I)
# preview.3 live: the documented one-line Profile (`kill_on: X`;
# `stall_min: 5`; `writes: a, b`.) read `X`; `stall_min: 5`;` as the kill
# string, so it never matched. A field ends at `;` or the line's end.
STALL_WRITES = re.compile(r"writes\s*[:=]\s*([^\n;]+)", re.I)


def stall_profile(profile: str):
    """(stall_min or None, [paths]) from a Monitor Profile's text."""
    m = STALL_MIN.search(profile)
    stall_min = int(m.group(1)) if m else None
    w = STALL_WRITES.search(profile)
    paths = [x.strip(" `'\"").rstrip(" `'\".")
             for x in w.group(1).split(",")] if w else []
    return stall_min, [x for x in paths if x]


DEADLINE_MIN = re.compile(r"(\d+(?:\.\d+)?)\s*min", re.I)


KILL_ON = re.compile(r"kill_on\s*[:=]\s*([^\n;]+)", re.I)


def kill_signatures(profile: str) -> list:
    """`kill_on: <string>[, <string>]` in a Monitor Profile: text whose
    appearance in the trial log is a crash-class failure (8.4.0-preview).
    Backticks and quotes around each entry are stripped."""
    out = []
    for m in KILL_ON.finditer(profile or ""):
        out += [x.strip().strip("`'\"").strip()
                for x in m.group(1).split(",")]
    return [x for x in out if x]


def deadline_minutes(body: str):
    """The ticket's `Deadline:` in minutes, or None. The field is
    arithmetic (`K × measured × 1.5 = N min`, v8.1.17); the LAST
    `<number> min` is the result."""
    hits = DEADLINE_MIN.findall(field(body, "Deadline"))
    return float(hits[-1]) if hits else None


def monitor_interval_min(cfg: dict, deadline) -> int:
    """v8.1.19 (B13): the poll interval is the Profile's, or Deadline/30
    if that is longer. ~2,600 Monitor polls across seven deployments
    produced no decision; a 25 h trial polled every 10 min cost 137
    sessions and 23 % of its loop (EBFT M3). About thirty looks at a
    trial is enough to see it die (journal/retro-20261015-cross-
    project.md, S4, B13)."""
    base = int(cfg.get("monitor", {}).get("interval_min", 10))
    return max(base, int(deadline // 30)) if deadline else base


def last_write(log: Path, paths: list) -> float:
    """Newest mtime across the trial log and every declared path,
    directories walked. 0.0 when nothing exists yet."""
    newest = log.stat().st_mtime if log.exists() else 0.0
    for raw in paths:
        p = Path(raw) if Path(raw).is_absolute() else ROOT / raw
        if p.is_dir():
            for d, _dirs, files in os.walk(p):
                for f in files:
                    try:
                        newest = max(newest, os.stat(Path(d) / f).st_mtime)
                    except OSError:
                        continue
        elif p.exists():
            newest = max(newest, p.stat().st_mtime)
    return newest


# 8.2.2: how long a trial gets between SIGTERM and SIGKILL. Two default
# `docker stop` timeouts in a row measure 20.3 s on the 2026-11-10 probe
# (10.17 s each), plus the files a handler writes. It is an upper bound:
# the wait ends the moment the group is empty, and `trial_stopped`
# records how long each stop actually took, so the next retro can size
# it from deployments rather than from this probe.
KILL_GRACE_SECONDS = 30
_monotonic, _sleep = time.monotonic, time.sleep     # never the test clock


def kill_grace(cfg: dict) -> float:
    """Seconds between SIGTERM and SIGKILL for this loop:
    `monitor.kill_grace_s` in goal.json, else the default. A trial whose
    shutdown is slow (a large checkpoint, a server that drains) says so
    once per loop instead of the framework guessing for every VM."""
    v = (cfg.get("monitor") or {}).get("kill_grace_s")
    return v if is_number(v) and v >= 0 else KILL_GRACE_SECONDS


def group_alive(pgid: int) -> bool:
    """True while the group has a member that is still RUNNING.

    8.2.4: a zombie answers signal 0. Where PID 1 does not reap -- a
    container started without an init -- a trial's dead children stay
    zombies, and the wait in kill_trial() ran the whole grace period on
    a group in which nothing was alive (probed 2026-11-10: 30.0 s, then
    a SIGKILL logged against nobody). /proc says which members are
    zombies; without /proc the signal's answer stands.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return True
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                # "<pid> (<comm>) <state> <ppid> <pgrp> ..."; comm may
                # itself contain spaces and parentheses.
                state, _ppid, pgrp = f.read().rsplit(")", 1)[1].split()[:3]
        except (OSError, IndexError, ValueError):
            continue
        if pgrp == str(pgid) and state != "Z":
            return True
    return False


def kill_trial(proc, grace: float = None) -> None:
    """Stop the trial's whole process GROUP: SIGTERM, a grace period
    (`grace`, default KILL_GRACE_SECONDS), then SIGKILL -- and return
    only when the group is gone.

    v8.1.5. Trials run under `shell=True`, so `proc` is the shell and
    the trainer is its child -- and a Trial field like `train.py &&
    report.py` is exactly the shape no shell can collapse into an exec.
    `proc.kill()` therefore reaped the shell and left the trial running:
    the first experiment run (2026-07-30) logged `trial_killed` at
    15:05:10 and the trial log kept growing until ~15:05:39. The driver
    then starts the RETRY's trial, so a real experiment ends with two
    trials on one GPU and one of them believed dead.

    `start_new_session=True` at launch puts the trial in its own process
    group so this cannot signal the driver.

    8.2.2. SIGTERM first. SIGKILL alone gave a trial no chance to stop
    its server, close its run record or write the partial file, and
    three loops in one deployment built an in-launch watchdog to stop
    themselves ahead of the driver
    (journal/from-taujudgeexp-retro-20261110.md, problem 6). A trial
    with no handler dies on SIGTERM exactly as it did on SIGKILL. The
    wait is on the GROUP, not on `proc`: for a pipeline or `a && b` the
    shell dies at once while its child is still cleaning up (probed
    2026-11-10), and returning then is the 8.1.5 incident again.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = None
    grace = KILL_GRACE_SECONDS if grace is None else grace
    t0, sigkill = _monotonic(), False
    if pgid is None:
        proc.kill()                    # already gone, or no group: best effort
    else:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        while True:
            proc.poll()                # reap the shell so the group can empty
            if not group_alive(pgid):
                break
            if _monotonic() - t0 >= grace:
                sigkill = True
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
                break
            _sleep(0.1)
    try:
        proc.wait(timeout=10)
    except TimeoutExpired:
        event("trial_kill_failed", detail=f"pid {proc.pid} outlived "
              f"SIGKILL -- check for an orphaned trial before retrying")
    took = round(_monotonic() - t0, 1)
    event("trial_stopped",
          detail=(f"still running {grace:g} s after SIGTERM -- "
                  f"SIGKILL" if sigkill
                  else f"gone {took} s after SIGTERM"),
          seconds=took, sigkill=sigkill)


def trial_command(body: str) -> str:
    """The shell command of a **Trial:** field.

    8.2.2: when the field's first line is one backticked span, that
    span is the command and whatever follows is a remark. The whole
    field used to go to bash, so a Planner's `(the driver launches
    this; output goes to `logs/...`)` on the next line was appended to
    the command and the trial died on its backtick before it started.
    An unquoted field is still taken whole: a second line there may be
    a second command.
    """
    raw = field(body, "Trial").strip()
    first = raw.splitlines()[0].strip() if raw else ""
    if len(first) > 2 and first.startswith("`") and first.endswith("`") \
            and not first.startswith("```"):
        return first[1:-1].strip()
    return raw.strip("` \t\n")


def run_trial(tid: str, body: str, st: dict, cfg: dict,
              attempt: int = 1) -> bool:
    """Launch the trial command; poll with Monitor; True if it SUCCEEDED.

    Returns False whenever the trial did not run to completion, so the
    caller never scores partial metrics. (v8.0 returned True after a
    crash-class kill and let the Evaluator grade a truncated run.)

    v8.1.1: ALSO False on a non-zero exit code. v8.1 covered only the
    exits the DRIVER causes -- budget kill, Monitor kill -- and still
    reported any self-inflicted death as completion. Consequences: a
    trial that died faster than one Monitor poll interval was invisible
    to both guards, and whatever stale artifact happened to be on disk
    was graded as its output. A non-zero exit is a RULE, and rules are
    decided here, not by a model (loop-protocol.md section 6).
    """
    # v8.1.3: strip markdown wrapping before this reaches shell=True.
    # A Planner with the habit that produced the Boundary defect writes
    # ``**Trial:** `python3 train.py` ``, and backticks are command
    # substitution: the inner command runs, then its stdout is executed.
    # Stripped here, not inside field() -- Spec and Monitor Profile are
    # prose handed to a model, where backticks are legitimate.
    trial_cmd = trial_command(body)
    if not trial_cmd:
        return True                       # build ticket: no trial phase
    gpus = gpu_count(body)                # 8.1.21: GPU-hours, not hours
    # v8.1.19 (B12/B13): the driver reads `Deadline:` -- to size the poll
    # interval and to WARN. It never kills on it alone: JEVI's Deadline
    # was 4x under on a healthy trial, and a kill there would have been
    # the sixth false kill of a healthy run in these retros. The
    # Monitor is told the number; a kill still needs its non-HEALTHY
    # verdict (and, for stall, the driver's clock).
    deadline = deadline_minutes(body)
    interval = 60 * monitor_interval_min(cfg, deadline)
    deadline_warned = False
    # v8.1.5: one log per ATTEMPT. This was keyed on the iteration and
    # opened "w", but run_trial runs once per attempt -- so the relaunch
    # that a RETRY buys truncated the log of the failure that bought it.
    # Seen live on the first experiment run (2026-07-30): attempt 1 died
    # on a `nan_loss` the Monitor classified INTERVENE, and attempt 2
    # overwrote the evidence within three minutes. Appending instead
    # would be worse -- the Monitor judges the TAIL, so a relaunch would
    # inherit the previous attempt's crash lines.
    log = ROOT / "logs" / f"trial-{st['iteration']}-{attempt}.log"
    log.parent.mkdir(exist_ok=True)
    trial_start = time.time()             # v8.1: never reset by polling
    last_poll = trial_start
    # 8.3.2: billed as the totals at launch plus elapsed time, so the
    # rounding is applied once, not accumulated -- rounding every
    # once-a-minute increment to 3 decimals drifted ~0.02 h per 100 polls.
    base_gpu = st.get("gpu_hours", 0.0)
    base_trial = st.get("trial_hours", 0.0)
    util = []                             # 8.3.2: GPU % samples, ~1/min

    def bill() -> None:
        """Charge elapsed trial wall-clock, idempotently."""
        elapsed = max(0.0, (time.time() - trial_start) / 3600)
        st["gpu_hours"] = round(base_gpu + elapsed * gpus, 3)
        # 8.3.2: the hours the GPU was held, whatever the device count --
        # the journal sets them against driver runtime.
        st["trial_hours"] = round(base_trial + elapsed, 3)
        save(STATE, st)

    def sample() -> None:
        u = gpu_util()
        if u is None:
            return
        util.append(u)
        g = st.setdefault("gpu_util", {"sum": 0.0, "n": 0})
        g["sum"], g["n"] = round(g["sum"] + u, 1), g["n"] + 1

    with log.open("w") as lf, contextlib.ExitStack() as guard:
        # start_new_session: the trial gets its own process group, so
        # kill_trial() can signal the whole group without ever reaching
        # the driver itself.
        # v8.1.16: `executable="/bin/bash"`. `shell=True` runs `/bin/sh`,
        # which on Debian/Ubuntu is dash, and the framework's own
        # `env.sh` idiom (`${BASH_SOURCE[0]}`) does not exist there --
        # a Phase that worked as a Run Command broke the moment it
        # became a Trial (journal/from-agentrl-retro-20260902.md,
        # problem 3). Run Commands run in the Generator's bash; the
        # Trial now runs in the same shell.
        proc = subprocess.Popen(trial_cmd, shell=True, cwd=ROOT,
                                executable="/bin/bash",
                                stdout=lf, stderr=subprocess.STDOUT,
                                start_new_session=True)
        # 8.2.2: whatever leaves this block -- a return, or an exception
        # anywhere on the Monitor path -- the trial does not outlive it.
        # Nothing wrapped the poll loop, so a raised dispatch left the
        # process group running with no driver watching it.
        guard.callback(lambda: proc.poll() is None
                       and kill_trial(proc, kill_grace(cfg)))
        interventions = 0
        # v8.1.16: the Monitor's memory. Every false kill in the aibench
        # campaigns -- five of six kills, each a replan and a human gate
        # -- was a signature undecidable from a 100-line window: a
        # litellm cost line logged 21,788 times and read HEALTHY five
        # polls running, then read as a crash on the sixth
        # (journal/from-aibench-retro-20260902.md, problem 1;
        # journal/from-agentrl-retro-20260902.md, problem 7). Two
        # deterministic parts: the Monitor is handed its own last three
        # verdicts, and a kill whose quoted evidence appeared in a window
        # a prior poll returned HEALTHY on is overruled by the driver --
        # that line was already judged normal for this run.
        while proc.poll() is None:
            time.sleep(min(interval, 60))
            end_check()               # preview.12: the guard stops the trial
            if proc.poll() is None:       # not an exited trial's 0 %
                sample()
            if time.time() - last_poll < interval:
                continue
            last_poll = time.time()
            # v8.1: bill as we go so a cap can trip DURING a long trial,
            # not only after it ends.
            bill()
            # v8.1.18: re-read the caps HERE too. Budgets were
            # hot-reloaded only between iterations (v8.1.6), so a cap
            # raised while a trial ran was compared against the `cfg`
            # captured at dispatch: `status` showed 12.2 / 20 GPU-h while
            # the driver killed the third seed at the old 12.0 and
            # escalated "budget exhausted" (JEV loop 5, 08:39;
            # journal/retro-20261015-cross-project.md, B4). The trial is
            # the only time a GPU cap can trip, so it is the one place
            # the reload must happen.
            reload_budgets(cfg)
            if budget_exceeded(st, cfg) in ("max_gpu_hours",
                                            "max_wall_hours"):
                kill_trial(proc, kill_grace(cfg))
                event("escalate", detail="budget exhausted during trial")
                return False
            tail = "\n".join(log.read_text(errors="ignore")
                             .splitlines()[-100:])
            profile = field(body, "Monitor Profile")
            stall_min, writes = stall_profile(profile)
            idle_min = max(0.0, (time.time() - last_write(log, writes))
                           / 60)
            stalled = stall_min is not None and idle_min > stall_min
            elapsed_min = (time.time() - trial_start) / 60
            if deadline and not deadline_warned \
                    and elapsed_min > 1.5 * deadline:
                deadline_warned = True
                event("deadline_exceeded",
                      detail=f"{tid}: {elapsed_min:.0f} min elapsed against "
                             f"a Deadline of {deadline:.0f} min (x1.5 = "
                             f"{1.5 * deadline:.0f}). Not a kill; the "
                             f"next Deadline is sized from this run.")
            # 8.4.0-preview (S1): no LLM Monitor. ~2,600 polls across
            # seven deployments, 331 in one and 503 in another, decided
            # nothing a trial's exit code or the stall clock did not
            # (journal/retro-20261015-cross-project.md S4; opd-pipe and
            # tauJudgeExp retros). The driver kills on what it can
            # measure: the stall clock, and a `kill_on:` string from the
            # Profile appearing in the log tail.
            hit = next((k for k in kill_signatures(profile) if k in tail),
                       None)
            if stalled:
                status = {"status": "INTERVENE", "signature": "stall",
                          "evidence": f"driver: no write to the trial log "
                                      f"or declared paths for "
                                      f"{idle_min:.0f} min "
                                      f"(stall_min {stall_min})"}
            elif hit:
                status = {"status": "INTERVENE", "signature": hit,
                          "evidence": f"kill_on `{hit}` in the log tail"}
            else:
                status = {"status": "HEALTHY", "signature": "none"}
            event("monitor", detail=status["status"],
                  signature=status["signature"])
            if status["status"] == "INTERVENE":
                interventions += 1
                kill_trial(proc, kill_grace(cfg))
                bill()
                st["last_intervention"] = status
                save(STATE, st)
                if interventions > 2:
                    event("escalate", detail="repeated interventions")
                else:
                    event("trial_killed", detail="crash-class: "
                          + str(status.get("signature", "")) + " -- RETRY")
                # v8.1: a killed trial is NOT an evaluable trial.
                return False
    bill()
    # v8.1.19 (C4): the trial's wall time goes on the record. The next
    # Planner's Deadline must be arithmetic on a MEASURED number
    # (v8.1.17), and the measurement lived only in a gitignored log
    # that one deployment preserved by hand (JEVI).
    event("trial_done",
          detail=f"{tid} attempt {attempt}: {(time.time() - trial_start) / 60:.0f} "
                 f"min wall, exit {proc.returncode}"
                 + (f", Deadline {deadline:.0f} min" if deadline else "")
                 + (f", GPU util mean {sum(util) / len(util):.0f}% over "
                    f"{len(util)} sample(s)" if util else ""),
          minutes=round((time.time() - trial_start) / 60, 1),
          exit=proc.returncode,
          gpu_util=round(sum(util) / len(util), 1) if util else None)
    if proc.returncode != 0:
        event("trial_failed",
              detail=f"trial exited {proc.returncode} -- see "
                     f"{log.relative_to(ROOT)}")
        return False
    return True


# ---------- phases ------------------------------------------------------

def owner_plan_prompt(kind: str, cfg: dict) -> str:
    """What the Planner is told for the owner's change or run."""
    common = (
        f"This is the owner's {kind.upper()}, not an experiment: no "
        f"Strategist wrote a contract and NO review will read your plan. "
        f"Experiment.md holds their words; Goal.md its constraints and "
        f"forbid lists; Design.md the decided design (a `decided` row "
        f"binds you). Plan per your instructions ('The owner's change or "
        f"run') and the mode skill for type '{cfg.get('type')}'. Plan.md "
        f"OPENS with a `## Contract` section holding one ```json block -- "
        f"the only contract this {kind} has; the deterministic gate reads "
        f"it and refuses any key but these: ")
    if kind == "change":
        return common + (
            '"design" (required: the Component of each Design.md row this '
            'change builds or alters, [] for none), "criteria" (optional: '
            'bars that read RED if the change did not work, each '
            'metric/op/value/source/probe; values only reported go under '
            'one {"reports": [...], "source": ...}), "preflight", '
            '"evaluation_cadence". Plan exactly what the owner said, the '
            'minimum that does it; when a stage changes, the example '
            '(scripts/example.sh) and its page change in the same plan. If '
            'it cannot be done as said, plan the nearest that can and say '
            'what differs under `## Differs from what the owner said`.\n')
    return common + (
        '"criteria" (required: one bar that reads RED when nothing ran -- '
        'what ran `>= 1`, "probe": "by construction: ..." -- and every '
        'value the run reports under one {"reports": [...], "source": '
        '...}; each source a NEW path only this run writes), "score" '
        '(when what it writes is what the project\'s ruler scores: that '
        'output directory), "preflight", '
        '"monitor", "evaluation_cadence". Plan the run as experiment '
        'tickets: a `**Trial:**` the driver launches, its Monitor Profile '
        'and Disk arithmetic, a one-item smoke before a long one. NO '
        'ticket may reach a file that was tracked when the run began: a '
        'run writes new outputs and changes nothing. A Boundary entry is '
        'one file or one directory, read literally -- no glob, no '
        '`{a,b}`. If the system must change before it can run '
        'what the owner named, say so in Plan.md under `## Needs a change '
        'first` and plan only what can run as it is.\n')


def phase_plan(cfg: dict, st: dict, replan_reason: str = "") -> None:
    # v8.1.15: a `loop.py replan "<reason>"` queued by the user arrives
    # via the state file -- main() passes nothing. Popped in memory
    # only; on a crash before this phase saves, the state on disk still
    # carries it and the resume re-pops it.
    end_check()                                             # preview.12
    replan_reason = replan_reason or st.pop("replan_reason", "")
    # 8.2.2: the cap is read BEFORE the Planner is bought. It was first
    # read in the contract review, so replan cap+1 paid for a Planner
    # session whose plan could never be gated. The reason stays queued:
    # raise the cap and the next start re-plans with it.
    reload_budgets(cfg)
    cap = cfg.get("budgets", {}).get("max_replans", 3)
    if replan_reason and st.get("replans", 0) > cap:
        st["replan_reason"] = replan_reason
        save(STATE, st)
        event("escalate", detail=f"budget exhausted: max_replans ({cap}) "
              f"-- replan #{st['replans']} is queued, not planned: "
              f"{replan_reason}")
        sys.exit(1)
    ledger = LEDGER.read_text() if LEDGER.exists() else "(empty)"
    ev = (ROOT / "Evaluation.md")
    kind = unit_kind(cfg)
    head = (
        f"Read Experiment.md (this experiment's contract: what it answers, "
        f"what each outcome means, its criteria) and Goal.md (the goal it "
        f"serves), then plan per your instructions and the mode skill for "
        f"type '{cfg.get('type', 'modify')}'.\n") if kind == "question" \
        else owner_plan_prompt(kind, cfg)
    prompt = (
        head + f"Trial ledger so far:\n{ledger}\n"
        + (f"\nThis is a REPLAN. Latest Evaluation.md:\n"
           f"{ev.read_text() if ev.exists() else '(none on disk)'}\n"
           f"Reason: {replan_reason}\n" if replan_reason
           else "") + score_note(cfg))
    claude(st, "planner", prompt)
    plan = ROOT / "Plan.md"
    n = sum(1 for _ in tickets(plan.read_text())) if plan.exists() else 0
    event("planned", detail=(f"{n} tickets" if plan.exists()
                             else "NO Plan.md was written"))
    # v8.1.4: a plan the driver cannot read is not a plan. This used to
    # log "0 tickets" and walk on -- paying for a contract review, then
    # parking a human at the gate, to approve a plan that would execute
    # nothing. It is rule-bound, so it is decided here and not by a model
    # (loop-protocol.md section 6): the Evaluator reads Markdown the way
    # a human does and cannot see that this regex will not match.
    if not n and not (plan.exists()
                      and stray_headings(plan.read_text())):
        event("escalate", detail=(
            "Plan.md has no ticket the driver can parse -- expected "
            "headings of the form `### Phase 1, Step 1: Title` (see "
            ".claude/rules/task-ticket-format.md). Nothing was executed."))
        save(STATE, st)
        sys.exit(1)
    st["phase"] = "contract_review"
    save(STATE, st)


MAX_REVISIONS = 1          # preview.11: one full review, one of the change
MAX_GATE_FIXES = 3         # deterministic refusals, which cost no round

# preview.11: what a contract review may send a plan back for. twaiOcrV2's
# second goal: 18 of 35 rounds were REVISE, each round's blockers new;
# four experiments ended at review with no ticket run ($134, 6 h), the
# last on a blocker its own round-2 fix had caused; and five plans the
# review passed still failed in execution. A review of 84 KB of text
# always finds something. So a blocker names one of these checks AND
# what goes wrong if the plan runs as written; the rest is advice the
# Generator and the audits carry. Mode 0 converged the same way (C1-C7).
CONTRACT_CHECKS = {
    "K1": "no criterion can read green without the work it stands for: "
          "an empty set, a file a fixture or a second ticket can write, a "
          "qualifier Goal.md or Experiment.md states and the Contract "
          "drops",
    "K2": "the plan can run as written: every command, path, key and "
          "import a Spec uses exists where it is used, and no two steps "
          "contradict each other",
    "K3": "nothing irreversible or forbidden is spent wrongly: a "
          "`forbid_*` path, data that may be read only once, evidence "
          "deleted or overwritten, a budget or disk the arithmetic "
          "exceeds",
    "K4": "nothing settled is contradicted: a `decided` row of Design.md "
          "(by what is BUILT; measuring a simpler way beside it is not "
          "building it), a constraint of Goal.md, a Ruled out entry re-run "
          "with nothing different",
    "K5": "the experiment can answer what it names: each outcome it "
          "pre-registered maps to something the tickets measure",
}
# After the last round an open blocker rides to the Generator as carry,
# except these: what they protect cannot be put back by a replan.
CONTRACT_ENDING = ("K3",)
CONTRACT_KEPT = "logs/contract-review"
BLOCKER_SHAPE = (
    '"blockers": [{"check": "K<n>", "claim": "<the defect: the ticket and '
    'the words>", "consequence": "<what goes wrong if the plan runs as '
    'written>"}], "carry": ["<advice for the Generator or a later audit, '
    'one line each>"]')


def is_counted(cfg: dict) -> bool:
    """An experiment whose result the goal counts: its contract says so,
    or one of its criteria writes a file Goal.md's `reached` reads. A
    panel reviews its contract and its first green; any other experiment
    has the single Evaluator."""
    if cfg.get("counted") is True:
        return True
    reads = [str(c.get("source")) for c in goal_cfg().get("reached") or []
             if isinstance(c, dict)]
    return any(fnmatch.fnmatchcase(src, pat) or src == pat
               for src in contract_sources(cfg) for pat in reads)


def contract_blockers(vd: dict, prior: list) -> tuple:
    """(the blockers standing after this verdict, advice). A blocker
    names a check and a consequence; `open` keeps a prior one by its id.
    Anything else the review said blocks nothing."""
    new, advice = [], []
    for b in (vd.get("blockers") or [])[:10]:
        check = str(b.get("check", "")).upper() if isinstance(b, dict) else ""
        claim = " ".join(str(b.get("claim", "")).split()) \
            if isinstance(b, dict) else " ".join(str(b).split())
        cons = " ".join(str(b.get("consequence", "")).split()) \
            if isinstance(b, dict) else ""
        if check in CONTRACT_CHECKS and claim and cons:
            new.append({"check": check, "claim": claim[:400],
                        "consequence": cons[:300]})
        elif claim:
            advice.append(f"{claim[:260]} (advice: it names no check "
                          f"K1-K{len(CONTRACT_CHECKS)} with a consequence)")
    still = {str(x).strip().upper() for x in vd.get("open") or []}
    kept = [b for b in prior if b["id"] in still]
    n = max((int(b["id"][1:]) for b in prior), default=0)
    for b in new:
        n += 1
        b["id"] = f"B{n}"
    if str(vd.get("verdict", "")).upper() != "OK" and not kept and not new:
        advice.append("the review said REVISE and named no blocker: "
                      + " ".join(str(vd.get("reason", "")).split())[:240])
    return kept + new, advice


def blocker_lines(blockers: list) -> str:
    return "\n".join(f"  [{b['id']} {b['check']}] {b['claim']} -- if left: "
                     f"{b['consequence']}" for b in blockers)


def contract_review_prompt(revision: int, prior: list) -> str:
    checks = "\n".join(f"  {k}: {t}" for k, t in CONTRACT_CHECKS.items())
    if not revision:
        return (
            "Mode 1 -- contract review. Read Experiment.md (the "
            "Strategist's contract under review: its `## From the "
            "direction to this experiment` section and its `## Contract` "
            "block), Plan.md, Goal.md, Findings.md, Design.md if there is "
            "one, and the Architecture Overview. Audit per your "
            "instructions. The review sends the plan back ONLY for a "
            "failure of one of these checks:\n" + checks + "\nA blocker "
            "names the check and what goes wrong if the plan runs as "
            "written. Everything else you find is advice: put it in "
            "`carry`, where the Generator and every later audit read it; "
            "it does not send the plan back. Write Evaluation.md and "
            'verdict.json {"verdict": "OK" | "REVISE", '
            + BLOCKER_SHAPE + "}.")
    return (
        "Mode 1 -- contract review, round 2: the change only. Round 1 "
        "sent the plan back for:\n" + blocker_lines(prior) + "\nThe "
        f"Planner revised Plan.md; what round 1 read is in {CONTRACT_KEPT}/ "
        f"(`diff -u {CONTRACT_KEPT}/Plan.md Plan.md`). Do two things only. "
        "(1) For each blocker above, check whether it is fixed, and list "
        "under `open` the ids that are NOT. (2) Read the CHANGED text by "
        "the same checks:\n" + checks + "\nA new blocker is allowed only "
        "where the text changed. Whatever else you notice in text that "
        "did not change is `carry` advice. This is the last round: an "
        "open blocker other than "
        + "/".join(CONTRACT_ENDING) + " rides to the Generator as carry "
        "and the experiment runs. Write Evaluation.md and verdict.json "
        '{"verdict": "OK" | "REVISE", "open": ["B1"], '
        + BLOCKER_SHAPE + "}.")


def phase_contract_review(cfg: dict, st: dict) -> None:
    """One full review, the Planner's revision, one review of the change.

    v8.1.4: reviews = revisions + 1; the driver never acts on a plan
    nothing reviewed and never pays for a revision nothing will review.
    v8.1.16: a review is remembered with the plan it read
    (`st["review"]`), so a restart does not buy it again.
    preview.11: a deterministic refusal costs no round (twaiOcrV2
    g2-e01, g2-e12 and the preview.9 experiment toy each lost an
    experiment to two of them); the review blocks on CONTRACT_CHECKS
    only; and after the last round an open blocker rides as carry
    unless it is one of CONTRACT_ENDING. An experiment is no longer
    ended by what a reviewer would have written differently.
    """
    memo = st.get("review") or {}
    resumed = memo if memo.get("plan_hash") == plan_hash() and (
        memo.get("verdict") == "OK" or (memo.get("verdict") == "REVISE"
                                        and "blockers" in memo)) else {}
    start = resumed.get("revision", 0)
    blockers = list(memo.get("blockers") or []) if start else []
    point = "contract" if is_counted(cfg) else ""
    plan = ROOT / "Plan.md"
    for revision in range(start, MAX_REVISIONS + 1):
        end_check()                                         # preview.12
        # v8.1.7: bounded by money as well as by rounds.
        reload_budgets(cfg)
        hard = budget_exceeded(st, cfg)
        if hard:
            event("escalate", detail=(
                f"budget exhausted during contract review: {hard} -- "
                f"stopping with nothing built, after {revision} "
                f"revision(s)"))
            sys.exit(1)
        # v8.1.6: the deterministic gate runs first and costs no review;
        # preview.11: nor a round.
        gate_fixes(st, lambda: plan_problems(
            cfg, plan.read_text() if plan.exists() else ""))
        h = plan_hash()
        if resumed and revision == start:
            v = resumed["verdict"]
            event("contract_review_reused",
                  detail=f"Plan.md is unchanged since its last review "
                         f"({v}, revision {start}) -- resuming "
                         f"without buying it again")
        else:
            # v8.1.19: the cap counts RE-REVIEWS, not the first review
            # of each plan phase.
            if revision:
                st["review_rounds"] = st.get("review_rounds", 0) + 1
            # an unreadable round 1 left nothing to review the change
            # against: round 2 is then a full review
            evaluator_verdict(st, contract_review_prompt(
                revision if blockers else 0, blockers or [])
                + score_note(cfg), point=point)
            # v8.1: fail-CLOSED on a missing or corrupt verdict.
            vd = load(VERDICT, {})
            v = vd.get("verdict")
            if v is None:
                event("contract_review_unreadable",
                      detail="no usable verdict.json -- treating as "
                             "REVISE")
                blockers = None
            else:
                blockers, advice = contract_blockers(vd, blockers or [])
                absorb_carry(st, {"carry": list(vd.get("carry") or [])
                                  + advice,
                                  "resolved": vd.get("resolved")},
                             f"contract review r{revision}")
                v = "REVISE" if blockers else "OK"
            st["review"] = {"plan_hash": h, "revision": revision,
                            "verdict": "OK" if v == "OK" else "REVISE"}
            if blockers is not None:
                st["review"]["blockers"] = blockers
            st.setdefault("review_log", []).append(
                f"replan #{st.get('replans', 0)} revision {revision}: "
                + ("OK" if v == "OK" else
                   "REVISE" if v is not None else "no verdict (REVISE)")
                + (f" [{', '.join(b['id'] + ' ' + b['check'] for b in blockers)}]"
                   if blockers else "")
                + ("" if revision else " -- first review, uncounted"))
            save(STATE, st)
        if v == "OK":
            event("contract_ok", detail="plan matches the goal contract")
            st["contract"] = (
                f"OK after {revision} revision(s), "
                f"${st.get('spent_usd', 0.0):.2f} spent pre-gate")
            st["phase"] = "gate"
            save(STATE, st)
            return
        if revision == MAX_REVISIONS:
            break                 # out of revisions: do not buy one more
        kept = ROOT / CONTRACT_KEPT
        kept.mkdir(parents=True, exist_ok=True)
        for name in ("Plan.md", "Experiment.md"):
            if (ROOT / name).exists():
                shutil.copy(ROOT / name, kept / name)
        event("contract_revise", detail=f"round {revision + 1}"
              + (": " + blocker_lines(blockers).strip()[:600]
                 if blockers else ""))
        claude(st, "planner",
               ("Contract review sent the plan back for exactly these. Fix "
                "each in Plan.md and change nothing else unless a fix "
                "requires it; Evaluation.md has the detail.\n"
                + blocker_lines(blockers)) if blockers else
               "Contract review returned no readable verdict. Read "
               "Evaluation.md and revise Plan.md accordingly.")
    if blockers is None:
        event("escalate", detail=(
            f"plan still failed contract review after {MAX_REVISIONS} "
            f"revision(s) -- the last review wrote no readable verdict"))
        sys.exit(1)
    ending = [b for b in blockers if b["check"] in CONTRACT_ENDING]
    if ending:
        event("escalate", detail=(
            f"plan still failed contract review after {MAX_REVISIONS} "
            f"revision(s), on what a replan cannot put back:\n"
            + blocker_lines(ending)))
        sys.exit(1)
    absorb_carry(st, {"carry": [
        f"open review blocker {b['check']}: {b['claim']} -- if left: "
        f"{b['consequence']}" for b in blockers]},
        "contract review, unresolved")
    event("contract_open",
          detail=f"{len(blockers)} blocker(s) still open after the last "
                 f"round ride as carry:\n" + blocker_lines(blockers))
    st["contract"] = (
        f"cleared with {len(blockers)} open blocker(s) carried "
        f"({', '.join(b['id'] + ' ' + b['check'] for b in blockers)}), "
        f"after {MAX_REVISIONS} revision(s)")
    st["phase"] = "gate"
    save(STATE, st)


def plan_hash() -> str:
    """Identity of the Plan.md on disk, for phase_contract_review()'s
    memory. Empty when there is no plan."""
    plan = ROOT / "Plan.md"
    if not plan.exists():
        return ""
    return hashlib.sha256(plan.read_bytes()).hexdigest()[:16]


def reload_budgets(cfg: dict) -> None:
    """Re-read ONLY the budget caps from goal.json, in place.

    v8.1.6. `cfg` was loaded once at startup, so raising a cap mid-loop
    meant killing tmux and restarting the driver -- and a restart costs
    an iteration (see phase_iterate). The 2026-07-31 run did this twice.
    Budgets are the user's dial and belong to the user; criteria are the
    contract and stay frozen (loop-protocol.md section 4), so this
    deliberately copies one key and not the object.
    """
    fresh = read_contract(EXPERIMENT)
    if not isinstance(fresh, dict):
        return                            # corrupt/absent: keep the caps
    b = fresh.get("budgets")
    if not isinstance(b, dict):
        return
    # 8.2.2: merge, and only numbers. Replacing the dict meant an edit
    # that dropped a key put that cap back to its Python default (for
    # `max_usd`, no cap); a string cap raised TypeError in
    # budget_exceeded(), mid-trial.
    bad = sorted(k for k, v in b.items() if not is_number(v))
    if bad:
        if cfg.get("_budgets_rejected") != b:
            cfg["_budgets_rejected"] = b
            event("budgets_rejected", detail="not a number: "
                  + ", ".join(bad) + " -- the previous caps stay in force")
        return
    merged = {**cfg.get("budgets", {}), **b}
    if merged != cfg.get("budgets"):
        cfg["budgets"] = merged
        event("budgets_updated", detail=json.dumps(merged, sort_keys=True))


def reload_criteria(cfg: dict) -> None:
    """Re-read `criteria` from goal.json -- ONLY when a gate has just
    cleared. The one bounded exception to Protocol #4.

    v8.1.19. Criteria were loaded once at startup, so an amendment the
    user made at the gate -- the one moment they are already editing the
    goal, with the Evaluator's CRITERIA CONCERN in front of them --
    reached the driver only through a restart, which costs an iteration
    and re-runs every preflight. Seven STAGES loops amended at a gate;
    six restarted, and the seventh (s17) did not and paid three
    output-gate retries, an adjudication and a restart anyway
    (journal/retro-20261015-cross-project.md, B7). Immutability stays
    the rule between gates: nothing else re-reads this key, and every
    change is written to events.jsonl as `criteria_amended` so the
    journal shows the contract that actually ran. A malformed amendment
    is refused (fail-closed) and the loaded criteria stand.
    """
    fresh = read_contract(EXPERIMENT)
    if not isinstance(fresh, dict) or "criteria" not in fresh:
        return
    new, old = fresh["criteria"], cfg.get("criteria", [])
    if new == old:
        return
    bad = []
    if not isinstance(new, list) or not new:
        bad.append("criteria must be a non-empty list")
    else:
        for i, c in enumerate(new):
            if not isinstance(c, dict) or any(
                    k not in c for k in ("metric", "op", "value", "source")):
                bad.append(f"criteria[{i}]: needs metric, op, value, source")
            elif c.get("op") not in OPS:
                bad.append(f"criteria[{i}]: op {c.get('op')!r}")
            else:
                bad += probe_problems(c, f"criteria[{i}]")      # 8.2.4
    if bad:
        event("criteria_amendment_refused",
              detail="Experiment.md criteria changed at the gate but are "
                     "malformed; the loaded criteria stand -- "
                     + "; ".join(bad))
        return
    cfg["criteria"] = new
    event("criteria_amended",
          detail="Experiment.md criteria amended at the gate: "
                 + "; ".join(criteria_diff(old, new)))


def criteria_diff(old: list, new: list) -> list:
    by_key = lambda cs: {crit_key(c): c for c in cs}
    o, n = by_key(old), by_key(new)
    return ([f"+ {k} {n[k]['op']} {n[k]['value']}" for k in n if k not in o]
            + [f"- {k}" for k in o if k not in n]
            + [f"~ {k}: {o[k]['op']} {o[k]['value']} -> "
               f"{n[k]['op']} {n[k]['value']}"
               for k in n if k in o and n[k] != o[k]])


def gate_cleared(cfg: dict, st: dict, what: str) -> None:
    """Everything a cleared plan or replan gate starts afresh: the
    criteria (the one bounded re-read), the contract the state file
    remembers, the plan commit, and the red-log map -- a new plan
    re-uses ticket IDs for different work (red_log_n)."""
    reload_criteria(cfg)
    st["criteria"] = cfg.get("criteria", [])
    st["red_iter"] = {}
    flush_pregate(what)


def criteria_at_resume(cfg: dict, st: dict) -> None:
    """Record a criteria edit made while the driver was stopped.

    8.2.5: `start` re-reads goal.json, so an edit made between an
    escalation and its resume took effect silently -- the one road past
    Protocol #4 without a `criteria_amended` event. One deployment's
    tower changed `ours_ok_rate >= 0.95` into a recorder plus `ours_ok
    >= 10` that way, and only a note and a carry line told the final
    audit (journal/from-ifw-retro-20261201.md problem 8). The edit is
    accepted, as at a gate -- validate_goal() has already refused a
    malformed one -- and recorded with its diff. A state from before
    8.2.5 has no contract on record: this start becomes the baseline.
    """
    new = cfg.get("criteria", [])
    old = st.get("criteria")
    if old is not None and old != new:
        event("criteria_amended",
              detail="goal.json criteria amended while the driver was "
                     "stopped (applied at resume): "
                     + "; ".join(criteria_diff(old, new)))
    st["criteria"] = new


def evaluator_verdict(st: dict, prompt: str, tier: str = "",
                      point: str = "") -> None:
    """Dispatch an Evaluator session whose contract is to write
    verdict.json, and re-dispatch ONCE if a LIVE session came back
    without one.

    v8.1.19. The dead-session retry (v8.1.13/17) covers a session that
    died; it never covered one that exited 0 having written nothing --
    STAGES s8 21:15: the absent verdict.json was read straight as
    ESCALATE and a human was woken for a session that simply forgot its
    last step (journal/retro-20261015-cross-project.md, B10). A dead
    session is NOT retried here a third time: claude() already did its
    two, and session_died says so.
    """
    members = panel_models() if point in PANEL_POINTS else []
    if members:                                             # preview.3
        panel_verdict(st, prompt, point, members)
        return
    if VERDICT.exists():
        VERDICT.unlink()                  # never read a stale verdict
    before = tree_snapshot()
    claude(st, "evaluator", prompt, tier=tier)
    if not VERDICT.exists() and not st.get("session_died"):
        event("verdict_missing",
              detail="evaluator returned without verdict.json -- "
                     "re-dispatching once")
        claude(st, "evaluator", prompt
               + "\n\nYour previous session ended WITHOUT writing "
                 "verdict.json. Write Evaluation.md and verdict.json this "
                 "time: a missing verdict is read as ESCALATE and wakes a "
                 "human.", tier=tier)
    restore_tree(before, "evaluator")


PANEL_NOTE = {
    "block": (
        "\n\nYou are one of {n} reviewers on a panel. You will not see the "
        "others and they will not see you. Your verdict BLOCKS only "
        "through `blockers` in verdict.json, each with evidence the "
        "driver re-checks in this tree: "
        '{{"claim": "...", "quote": {{"file": "<path in this tree>", '
        '"text": "<exact text in it, 8+ characters>"}}}} or '
        '{{"claim": "...", "cmd": "<a read-only command, under 120 s>", '
        '"expect": "<text its output contains>"}}. A concern you cannot '
        "back this way still goes in Evaluation.md and `reason`: it "
        "reaches the Planner as advice and the user in the final "
        "evaluation, but it does not block."),
    "declaration": (
        "\n\nYou are one of {n} reviewers on a panel, blind to the "
        "others. The majority decides; a dissent is written into the "
        "user's final evaluation, so give your reason in one paragraph."),
    "conclusion": (
        "\n\nYou are one of {n} reviewers on a panel, blind to the "
        "others. Every member's audit is shown to the user side by "
        "side."),
}


def make_snapshot(tree: str, i: int):
    """A detached worktree holding the tree as the next commit would
    record it, plus copies of the ignored files (symlinks above
    PANEL_COPY_MAX, and `logs/` always, so denials and shell-write logs
    land where the driver reads them). None when git cannot make one --
    that member abstains."""
    if not tree:
        return None
    base = Path(tempfile.mkdtemp(prefix=f"cdd-panel-{os.getpid()}-{i}-"))
    path = base / "tree"
    q = shlex.quote(str(path))
    if sh(f"git worktree add --detach --no-checkout {q} HEAD").returncode:
        shutil.rmtree(base, ignore_errors=True)
        return None
    for c in (f"git read-tree {tree}", "git checkout-index -a -f"):
        r = subprocess.run(c, shell=True, cwd=path, text=True,
                           capture_output=True)
        if r.returncode:
            drop_snapshot(path)
            return None
    ign = sh("git ls-files --others --ignored --exclude-standard "
             "--directory -z").stdout.split("\0")
    for rel in (x.rstrip("/") for x in ign if x.strip("/")):
        if rel == "logs" or rel.startswith((".git/", "logs/")) \
                or "__pycache__" in rel:
            continue
        src, dst = ROOT / rel, path / rel
        if dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        du = subprocess.run(["du", "-sb", str(src)], text=True,
                            capture_output=True).stdout.split()
        size = int(du[0]) if du and du[0].isdigit() else PANEL_COPY_MAX + 1
        try:
            if size > PANEL_COPY_MAX:
                dst.symlink_to(src)
            elif src.is_dir() and not src.is_symlink():
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
        except OSError:
            pass
    (ROOT / "logs").mkdir(exist_ok=True)
    if not (path / "logs").exists():
        (path / "logs").symlink_to(ROOT / "logs")
    return path


def drop_stale_snapshots() -> None:
    """Remove the snapshots of a panel whose driver is gone (killed or
    crashed mid-review: the toy's interrupted third review left three
    registered worktrees in /tmp). A live driver's are kept -- another
    worktree of this repository may be running its own panel."""
    for ln in sh("git worktree list --porcelain").stdout.splitlines():
        m = re.match(r"worktree (.*/cdd-panel-(\d+)-\d+-[^/]+/tree)$", ln)
        if not m:
            continue
        try:
            os.kill(int(m.group(2)), 0)
            continue                               # its driver is alive
        except ProcessLookupError:
            pass
        except OSError:
            continue
        drop_snapshot(Path(m.group(1)))


def drop_snapshot(path) -> None:
    if path is None:
        return
    sh(f"git worktree remove --force {shlex.quote(str(path))}")
    shutil.rmtree(Path(path).parent, ignore_errors=True)
    sh("git worktree prune")


def verify_blocker(b, tree, reviewed=()) -> str:
    """"" when the driver reproduced a blocker's evidence in `tree`,
    else why not. A quote must be in the file; a command must pass the
    hook as the Evaluator and print `expect` within PANEL_CMD_TIMEOUT."""
    if not isinstance(b, dict):
        return "not an object"
    norm = lambda t: " ".join(str(t).split())
    q = b.get("quote")
    if isinstance(q, dict):
        rel, text = str(q.get("file", "")), norm(q.get("text", ""))
        f = (Path(tree) / rel).resolve()
        if len(text) < 8:
            return "quote shorter than 8 characters"
        if rel.lstrip("./") in reviewed:
            return (f"a quote of {rel}, the text under review, shows its "
                    f"wording, not a defect")
        if not rel or not (str(f).startswith(str(Path(tree).resolve()))
                           or str(f).startswith(str(ROOT.resolve()))):
            return f"quote file {rel!r} is outside the tree"
        try:
            body = norm(f.read_text(errors="ignore"))
        except OSError:
            return f"quote file {rel!r} does not exist"
        return "" if text in body else f"quote not found in {rel}"
    cmd, expect = b.get("cmd"), norm(b.get("expect", ""))
    if not isinstance(cmd, str) or not cmd.strip() or not expect:
        return "no quote, and no cmd with an expect"
    hook = Path(tree) / ".claude" / "hooks" / "enforce_authority.py"
    env = {**os.environ, "CDD_ROLE": "evaluator",
           "CLAUDE_PROJECT_DIR": str(tree)}
    h = subprocess.run([sys.executable, str(hook)], input=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": cmd}}),
        text=True, capture_output=True, env=env, cwd=tree)
    if h.returncode == 2:
        return "the hook denies the command"
    try:
        r = subprocess.run(["bash", "-c", cmd], cwd=tree, env=env,
                           text=True, capture_output=True,
                           timeout=PANEL_CMD_TIMEOUT)
    except TimeoutExpired:
        return f"the command ran past {PANEL_CMD_TIMEOUT} s"
    return "" if expect in norm(r.stdout + r.stderr) else \
        "the command's output does not contain `expect`"


def panel_combine(point: str, members: list) -> tuple:
    """(verdict dict, Panel section text, split?) from the members'
    results [{model, verdict, evaluation, checked}], by the rule for
    `point`. Pure: the driver's whole judgement of a panel is here."""
    valid = [m for m in members if isinstance(m.get("verdict"), dict)]
    lines = [f"- {m['model']}: " + (str(m['verdict'].get('verdict'))
                                    if m in valid else "no verdict (abstains)")
             for m in members]
    if len(valid) < 2:
        if not valid:
            return None, "\n".join(lines + ["- no member wrote a verdict"]), False
        v = dict(valid[0]["verdict"])
        note = (f"panel degraded to one member ({valid[0]['model']}): "
                f"{len(members) - 1} abstained")
        v["reason"] = f"[{note}] " + str(v.get("reason", ""))
        v["panel_note"] = note          # preview.8: the record says so
        v.pop("_verified", None)        # only the driver may say so
        return v, "\n".join(lines + [f"- {note}"]), False
    words = [str(m["verdict"].get("verdict", "")).upper() for m in valid]
    split = len(set(words)) > 1
    if point in PANEL_PASS:
        ok_word = PANEL_PASS[point]
        blocking, advice, unverified = [], [], []
        for m in valid:
            good = [c for c, why in m["checked"] if not why]
            bad = [(c, why) for c, why in m["checked"] if why]
            w = str(m["verdict"].get("verdict", "")).upper()
            if good:
                blocking.append((m, w if w != ok_word else "", good))
            elif w != ok_word:
                advice.append(f"{m['model']}: {w} without verified evidence "
                              f"-- {' '.join(str(m['verdict'].get('reason', '')).split())[:240]}")
            for c, why in bad:
                lines.append(f"  - {m['model']} blocker NOT verified ({why}): "
                             f"{str(c.get('claim', ''))[:200]}")
                unverified.append(f"{m['model']}: {str(c.get('claim', ''))[:300]}"
                                  f" (not counted: {why})")
        carry = [a[:300] for a in advice]
        if blocking:
            sev = [w for _m, w, _g in blocking if w in PANEL_SEVERITY]
            word = min(sev, key=PANEL_SEVERITY.index) if sev else \
                ("RETRY" if point == "first_green" else "REVISE")
            claims = [f"{m['model']}: {c.get('claim', '')}"
                      for m, _w, good in blocking for c in good]
            v = {"verdict": word,
                 "reason": "panel -- verified blocker(s): "
                           + " | ".join(claims),
                 "evidence": [str(c) for _m, _w, good in blocking
                              for c in good][:20],
                 "issues": claims + [f"advisory: {a}" for a in advice],
                 "carry": carry}
        else:
            v = {"verdict": ok_word,
                 "reason": "panel -- no verified blocker"
                           + (f"; advisory: {' | '.join(advice)}"
                              if advice else ""),
                 "evidence": [e for m in valid
                              for e in m["verdict"].get("evidence") or []][:20],
                 "issues": [f"advisory: {a}" for a in advice],
                 "carry": carry}
        if point == "goal":                       # preview.4 (G1-G5)
            v["_verified"] = [dict(c, model=m["model"])
                              for m, _w, good in blocking for c in good]
            qs = [[str(q) for q in (m["verdict"].get("questions") or [])]
                  for m in valid]
            v["questions"] = [q[i] for i in range(max(map(len, qs), default=0))
                              for q in qs if i < len(q)][:GOAL_QUESTIONS_MAX]
            v["advice"] = [f"{m['model']}: {a}" for m in valid
                           for a in (m["verdict"].get("advice") or [])] \
                + unverified + advice
        if point == "contract":                   # preview.11
            # the verified blockers, for the driver to class; a prior
            # blocker stays open when most members say it is
            v["blockers"] = [c for _m, _w, good in blocking for c in good]
            votes = [{str(x).strip().upper()
                      for x in (m["verdict"].get("open") or [])}
                     for m in valid]
            v["open"] = sorted(i for i in set().union(*votes)
                               if sum(i in s for s in votes) * 2 > len(valid))
        lines.append(f"- combined: {v['verdict']} ({len(blocking)} member(s) "
                     f"with verified evidence)")
        return v, "\n".join(lines), split
    if point == "declaration":
        yes = [m for m in valid
               if str(m["verdict"].get("verdict", "")).upper() == "CONFIRM"]
        no = [m for m in valid if m not in yes]
        ok = len(yes) * 2 > len(valid)
        major, minor = (yes, no) if ok else (no, yes)
        reason = (f"panel {len(yes)}/{len(valid)} CONFIRM"
                  + (" (a tie is not a confirmation)"
                     if len(yes) * 2 == len(valid) else "") + ". "
                  + (f"Dissent -- " + "; ".join(
                      f"{m['model']}: {' '.join(str(m['verdict'].get('reason', '')).split())[:300]}"
                      for m in minor) + ". " if minor else "")
                  + "Majority: " + " ".join(
                      str(major[0]["verdict"].get("reason", "")).split()))
        lines.append(f"- combined: {'CONFIRM' if ok else 'REJECT'}")
        return {"verdict": "CONFIRM" if ok else "REJECT",
                "reason": reason}, "\n".join(lines), split
    # conclusion: the first member's answer, every member's audit shown
    v = dict(valid[0]["verdict"])
    v["conclusion_audit"] = " ".join(
        f"[{m['model']}] {' '.join(str(m['verdict'].get('conclusion_audit', '(none)')).split())}"
        for m in valid)
    seen, samples = set(), []
    for m in valid:
        for x in (m["verdict"].get("samples") or [])[:3 if m is valid[0] else 1]:
            if isinstance(x, dict) and x.get("path") not in seen:
                seen.add(x.get("path"))
                samples.append(x)
    v["samples"] = samples
    dec = []                                   # preview.7: every member's
    for m in valid:
        for x in m["verdict"].get("decisions") or []:
            if str(x).strip() and str(x).strip() not in dec:
                dec.append(str(x).strip())
    v["decisions"] = dec
    v["disclosed"] = list(dict.fromkeys(
        str(x).strip() for m in valid
        for x in m["verdict"].get("disclosed") or [] if str(x).strip()))
    # preview.3 live: three blind answers never match word for word, so
    # comparing their text marked every conclusion "split". Each answer is
    # shown; split means only that the verdict words differ.
    lines += [f"- answer [{m['model']}]: "
              f"{' '.join(str(m['verdict'].get('answer', '')).split())[:300]}"
              for m in valid]
    lines.append("- combined: the first member's answer; every audit shown")
    return v, "\n".join(lines), split


def panel_verdict(st: dict, prompt: str, point: str, members: list) -> None:
    """Run the panel for one decision and leave ONE verdict.json and one
    Evaluation.md in the tree, so every caller reads it as before."""
    import threading
    VERDICT.unlink(missing_ok=True)
    drop_stale_snapshots()
    tree = tree_snapshot()
    kind = "block" if point in PANEL_PASS else point
    note = PANEL_NOTE[kind].format(n=len(members))
    snaps = [make_snapshot(tree, i) for i in range(len(members))]
    denials_before = denials_seen()
    base = st.get("spent_usd", 0.0)
    results = [{"model": m, "verdict": None, "evaluation": "",
                "checked": [], "sub": None} for m in members]
    event("panel", detail=f"{point}: {len(members)} evaluators in parallel "
                          f"-- {', '.join(members)}")

    def run(i):
        snap, res = snaps[i], results[i]
        if snap is None:
            return
        sub = {"kind": st.get("kind"), "spent_usd": base,
               "panel_file": str(ROOT / "logs" / f"panel-{i}-state.json")}
        res["sub"] = sub
        vpath = snap / "verdict.json"
        claude(sub, "evaluator", prompt + note, panel_model=members[i],
               cwd=snap)
        if not vpath.exists() and not sub.get("session_died"):
            claude(sub, "evaluator", prompt + note + "\n\nYour previous "
                   "session ended WITHOUT writing verdict.json. Write "
                   "Evaluation.md and verdict.json this time.",
                   panel_model=members[i], cwd=snap)
        v = load(vpath, None)
        res["verdict"] = v if isinstance(v, dict) else None
        ev = snap / "Evaluation.md"
        res["evaluation"] = ev.read_text(errors="ignore") if ev.exists() else ""
        if res["verdict"] and kind == "block":
            res["checked"] = [
                (b, (goal_blocker_problem(b) if point == "goal" else "")
                 or verify_blocker(b, snap, PANEL_REVIEWED.get(point, ())))
                for b in (res["verdict"].get("blockers") or [])[:10]]
        if res["verdict"] is not None:          # for the record and retro
            d = ROOT / "logs" / "panel"
            d.mkdir(parents=True, exist_ok=True)
            save(d / f"{re.sub(r'[^0-9]', '', now())[:14]}-{point}-"
                     f"{re.sub(r'[^A-Za-z0-9.-]', '_', members[i])}.json",
                 {**res["verdict"], "checked": [
                     why or "verified" for _b, why in res["checked"]]})

    threads = [threading.Thread(target=run, args=(i,))
               for i in range(len(members))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for res in results:                       # one bill, on the caller
        sub = res.pop("sub")
        if not sub:
            continue
        st["spent_usd"] = round(st.get("spent_usd", 0.0)
                                + sub.get("spent_usd", base) - base, 4)
        for k, r in (sub.get("roles") or {}).items():
            tot = st.setdefault("roles", {}).setdefault(
                k, {"sessions": 0, "minutes": 0.0, "usd": 0.0})
            for f in ("sessions", "minutes", "usd"):
                tot[f] = round(tot[f] + r.get(f, 0), 4)
            for m, n in (r.get("models") or {}).items():
                tot.setdefault("models", {})[m] = \
                    tot.get("models", {}).get(m, 0) + n
        Path(sub["panel_file"]).unlink(missing_ok=True)
    for snap in snaps:
        drop_snapshot(snap)
    new_denials = denial_records()[denials_before:]
    if new_denials:
        event("hook_denials", detail=f"evaluator panel: {len(new_denials)} "
              "authority denial(s) -- " + "; ".join(
                  " | ".join(f for f in ln.split("\t")[2:5] if f)[:240]
                  for ln in new_denials))
    st["session_died"] = all(r["verdict"] is None for r in results)
    v, panel_text, split = panel_combine(point, results)
    if point == "goal" and isinstance(v, dict) and "_verified" in v:
        st["goal_verified"] = v.pop("_verified")    # checked in snapshots
    body = [f"# Evaluation -- panel of {len(members)} ({point})", "",
            "## Panel", panel_text, ""]
    for r in results:
        body += [f"## {r['model']}", "",
                 r["evaluation"].strip() or "(no Evaluation.md)", ""]
    (ROOT / "Evaluation.md").write_text("\n".join(body))
    if v is not None:
        save(VERDICT, v)
    rec = {"ts": now(), "point": point, "split": split,
           "members": {r["model"]: (r["verdict"] or {}).get("verdict")
                       for r in results},
           "combined": (v or {}).get("verdict")}
    with (ROOT / PANEL_LOG).open("a") as f:
        f.write(json.dumps(rec) + "\n")
    event("panel_done", detail=f"{point}: " + ", ".join(
        f"{k.split(':')[-1]} {w}" for k, w in rec["members"].items())
        + f" -> {rec['combined']}" + (" (split)" if split else ""))
    save(state_file(st), st)



def milestone_ticket(cfg: dict, plan_text: str, todo: list, tid: str,
                     body: str) -> bool:
    """Is this ticket a milestone, audited now under `milestone`
    cadence (preview.3, P1)?"""
    if field(body, "Audit").strip().lower() == "required" \
            or field(body, "Trial").strip():
        return True
    if any(o == tid for owners in criterion_owners(cfg, plan_text)
           for o, _b in owners):
        return True
    nxt = todo[1] if len(todo) > 1 and todo[0][0] == tid else None
    return bool(nxt and field(nxt[2], "Trial").strip())


def unaudited_text(st: dict) -> str:
    """What a milestone audit must also cover."""
    u = st.get("unaudited") or []
    if not u:
        return ""
    return (f" Committed since `{u[0]['base'][:12]}` without their own "
            f"audit: {', '.join(x['ticket'] for x in u)} -- audit them "
            f"too: `git diff {u[0]['base'][:12]}` shows them and this "
            f"ticket together.")


def adjudicate_stop(st: dict, tid: str, tail: str, cap: int = 0,
                    trial: bool = False) -> dict:
    """Route a Generator stop -- REPLAN, RETRY, or ESCALATE -- decided
    by one bounded read-only Evaluator session, not by the driver.

    v8.1.15. A Generator stop used to be an unconditional escalate, so
    REPLAN -- fresh Planner + ledger + human re-gate, built for exactly
    the "plan is defective" case -- fired ZERO times in fifteen deployed
    loops: its only entrance was an Evaluator Mode-2 verdict, and a stop
    returned before any Evaluator ran. Every plan defect the Generator
    caught therefore woke a human to do what a Planner session does
    (2026-08-18 12:23: a Spec contradicting a fact Goal.md declared
    established; 2026-08-02: three consecutive escalations at tickets
    7-8, all downstream of one under-tested setup ticket). The manual
    pipeline already does this right: a mid-execution spec contradiction
    goes to a Planner revision session and the human's only touch is a
    `git revert` (journal/retro-20260824-aibench.md, rec 3).

    The old routing's rationale -- "never burn trial budget on a defect
    no trial can fix" -- argues against RETRY, not against replanning: a
    REPLAN burns no trial budget. The human still approves every replan
    at its gate; the touchpoint changes shape from diagnosis to
    approval. Fail-CLOSED: an adjudicator that died or wrote junk
    decides nothing, and the stop escalates exactly as it always did.
    """
    if VERDICT.exists():
        VERDICT.unlink()                  # never read a stale verdict
    if cap:
        # v8.1.16: the retry CAP takes the same route as a stop. The
        # question is different -- the plan was executable enough to
        # attempt three times -- so the RETRY branch asks for what the
        # ledger says the fourth attempt must do, and is granted once.
        what = (f"Mode 3 -- retry-cap adjudication. The Generator's "
                f"{cap} attempts on ticket '{tid}' were ALL rejected. "
                f"The ledger's verdicts for it, oldest first:\n\n{tail}"
                f"\n\nRead Plan.md, Experiment.md, Goal.md, the trial ledger "
                f"and `git log` per your instructions, and decide "
                f"whether the attempts are converging on a real defect "
                f"or circling. verdict.json's verdict MUST be one of: "
                f"REPLAN (the plan is defective and a fresh plan could "
                f"fix it), RETRY (the attempts are converging and ONE "
                f"more is warranted -- say exactly what it must do "
                f"differently; this is granted once), or ESCALATE (the "
                f"defect implicates Experiment.md/Goal.md, authority, or "
                f"anything no replan can fix). Write Evaluation.md and "
                f"verdict.json.")
        fallback = (f"generator failed after {cap} attempts -- and the "
                    f"cap adjudication returned no usable verdict")
    else:
        what = (f"Mode 3 -- stop adjudication. The Generator stopped on "
                f"ticket '{tid}' and reported:\n\n{tail}\n\n"
                f"Read Plan.md, Experiment.md, Goal.md and the trial ledger "
                f"per your instructions, and decide where the defect "
                f"lives. verdict.json's verdict MUST be one of: REPLAN "
                f"(the plan is defective and a fresh plan could fix it), "
                f"RETRY (the plan is executable as written and the "
                f"Generator misread it -- say exactly what it missed), "
                f"or ESCALATE (the defect implicates Experiment.md/Goal.md, "
                f"authority, or anything no replan can fix). Write "
                f"Evaluation.md and verdict.json.")
        fallback = (f"generator stopped: {tail} -- and the stop "
                    f"adjudication returned no usable verdict")
    if trial:
        # v8.1.19 (B11): a Trial that failed twice with an IDENTICAL
        # config is adjudicated, not relaunched a third time. Protocol #5
        # covers nondeterministic deaths; JEV loop 3 relaunched a vLLM
        # OOM verbatim and bought nothing.
        what = (f"Mode 3 -- trial-failure adjudication. The Trial for "
                f"ticket '{tid}' did not complete on {cap} consecutive "
                f"attempts with an IDENTICAL launch config, so relaunching "
                f"bought nothing. The failures, oldest first:\n\n{tail}\n\n"
                f"Read Plan.md, Experiment.md, Goal.md, the trial ledger and "
                f"the trial logs per your instructions, and decide where "
                f"the defect lives. verdict.json's verdict MUST be one of: "
                f"REPLAN (the Trial line, its config or the environment "
                f"it assumes is defective and a fresh plan could fix it), "
                f"RETRY (the deaths are plausibly nondeterministic and ONE "
                f"more identical launch is warranted -- granted once), or "
                f"ESCALATE (the defect implicates Experiment.md/Goal.md, the "
                f"host, or anything no replan can fix). Write "
                f"Evaluation.md and verdict.json.")
        fallback = (f"trial did not complete {cap} times -- and the "
                    f"adjudication returned no usable verdict")
    evaluator_verdict(st, what)
    v = load(VERDICT, {})
    absorb_carry(st, v, f"adjudication of {tid}")
    if v.get("verdict") not in ("REPLAN", "RETRY", "ESCALATE"):
        v = {"verdict": "ESCALATE", "reason": fallback, "evidence": []}
    kind = " (trial)" if trial else " (retry cap)" if cap else ""
    event("stop_adjudicated",
          detail=f"{tid}{kind}: {v['verdict']} -- "
                 + str(v.get("reason", "")))
    return v


STATUS_LINE = re.compile(r"^[ \t>*_`#-]*STATUS:[ \t*_`]*(\w+)", re.M)


def reported_stop(rep: str) -> bool:
    """Did this Generator stop? Its first status LINE says. preview.15
    (journal/retro-20261217-twaiocrv2.md, problem 7.5): the test was a
    substring of the whole report, so `STATUS: pass` above a note that
    quoted the last attempt's `STATUS: stopped` was read as a stop."""
    m = STATUS_LINE.search(rep)
    return m.group(1).lower() == "stopped" if m \
        else "STATUS: stopped" in rep


def ledger_append(row: dict) -> None:
    """One ledger row, written and closed (8.2.2: four sites used
    `LEDGER.open("a").write(...)` and left the handle to the collector)."""
    with LEDGER.open("a") as f:
        f.write(json.dumps(row) + "\n")


def ledger_rows() -> list:
    rows = []
    if LEDGER.exists():
        for line in LEDGER.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


# Tokens of an **Output:** field that look like paths. Free prose is
# tolerated: only a token the ticket's own Boundary covers is checked,
# so "read/write" or "v1.0" in a sentence cannot become a missing file.
OUTPUT_TOKEN = re.compile(r"[\w./*?\[\]-]+")


def output_paths(body: str) -> list:
    bnd = boundary_paths(body)
    out = []
    for tok in OUTPUT_TOKEN.findall(field(body, "Output")):
        p = tok.strip("`'\".,;:()").replace("\\", "/")
        if not p or ("/" not in p and "." not in p):
            continue
        if any(covers(b, p.lower()) for b in bnd) and p not in out:
            out.append(p)
    return out


def output_gaps(body: str, tid: str, iteration: int, dispatched: float,
                crit: list, due: list, red_n: int = 0) -> list:
    """What a PASS would be claiming that is not on disk. Empty = clean.

    v8.1.16. A ticket could PASS having produced nothing: the verdict
    chain tested `trial_ok` and `regressed` and nothing else, so an
    Evaluator that read a clean diff -- or a `final-pass` cadence that
    deferred the audit -- waved through a ticket whose Output files
    were never written, whose Run Command's last stage never ran, or
    whose OWN criteria printed FAIL. Three times in two aibench loops
    (journal/from-aibench-retro-20260902.md, problem 3; the IFEval
    postmortem's item 1), each caught one iteration and one opus audit
    later than this check costs. Three things, all mechanical:

      * every path the ticket's **Output:** names, that its Boundary
        covers, exists (globs must match something);
      * if the ticket has a **Run Command:**, it ran under this dispatch:
        `logs/ticket-<n>.log` is non-empty, or `logs/latest.log` was
        written since the Generator was dispatched -- either name the
        rules allow;
      * no criterion this ticket OWNS (criteria_due: due, and owed by
        this ticket) reads red. A ticket that owns the evidence and
        leaves it red has not done what it exists to do.

    A miss is a RETRY carrying exactly what is missing, and no audit is
    bought for it. Fail-closed, like every other deterministic gate.
    """
    gaps = []
    for p in output_paths(body):
        if any(ch in p for ch in "*?["):
            hit = bool(list(ROOT.glob(p)))
        else:
            hit = (ROOT / p).exists()
        if not hit:
            gaps.append(f"Output `{p}` does not exist")
    if field(body, "Run Command").strip():
        tlog = ROOT / "logs" / f"ticket-{iteration}.log"
        latest = ROOT / "logs" / "latest.log"
        # 2 s of slack: a filesystem's mtime clock can trail time.time()
        # by a tick, and a false "did not run" costs an attempt.
        ran = (tlog.exists() and tlog.stat().st_size > 0) or \
              (latest.exists()
               and latest.stat().st_mtime >= dispatched - 2)
        if not ran:
            gaps.append(f"the Run Command left no log (logs/ticket-"
                        f"{iteration}.log is missing or empty and "
                        f"logs/latest.log was not written) -- it did not "
                        f"run to completion under tee")
    # 8.1.21: TDD is checkable or it is prose. 78 of 93 code tickets in
    # one deployment wrote the code first and the tests after
    # (journal/from-opd-pipe-retro-20261025.md, problem 10). A ticket
    # with a Test Contract leaves its FIRST, failing test run on disk;
    # the Evaluator's planted failure still judges whether the tests
    # are worth anything. `red_n` is the iteration the ticket FIRST ran
    # in under this plan (red_log_n()), so a resume does not ask again.
    tc = field(body, "Test Contract")
    if tc.strip() and not NO_CONTRACT.match(tc) \
            and field(body, "Run Command").strip():
        n = red_n or iteration
        red = ROOT / "logs" / f"tdd-red-{n}.log"
        if not (red.exists() and red.stat().st_size > 0):
            gaps.append(f"no red run on record: logs/tdd-red-{n}"
                        f".log is missing or empty -- tee the Test "
                        f"Contract's first run, before implementing, to "
                        f"it (generator-protocol.md 3b)")
    for r, (d, owner) in zip(crit, due):
        if d and owner == tid and not r.get("ok"):
            gaps.append(f"owned criterion reads red: {criteria_line(r)}")
    return gaps


def red_log_n(st: dict, tid: str) -> int:
    """The `<n>` of this ticket's `logs/tdd-red-<n>.log`: the iteration
    it first ran in under the current plan.

    8.2.5: it was the CURRENT iteration, and an escalation's resume
    starts a new one -- so a ticket whose tests had already gone red,
    and whose code was already written, failed the output gate for a
    missing red log (a wasted RETRY in two loops) or "rebuilt" one (a
    third), journal/from-ifw-retro-20261201.md problem 1. Retries of
    one ticket always shared the log; a resume now shares it too. A
    cleared gate empties the map (gate_cleared).
    """
    first = st.setdefault("red_iter", {})
    if tid not in first:
        first[tid] = st["iteration"]
        save(STATE, st)
    return first[tid]


def phase_iterate(cfg: dict, st: dict) -> None:
    while True:
        end_check()                                         # preview.12
        reload_budgets(cfg)
        reason = budget_exceeded(st, cfg)
        if reason:
            event("escalate", detail=f"budget exhausted: {reason}")
            return
        plan = (ROOT / "Plan.md")
        plan_text = plan.read_text()
        all_tickets = list(tickets(plan_text))
        todo = [(i, t, b) for i, t, b, done in all_tickets if not done]
        # v8.1.4: "unreadable" and "finished" are not the same state.
        # todo was computed straight off tickets(), so a plan with no
        # parseable ticket produced `all_tickets_done` with nothing built
        # and walked to the final gate as if the work were complete. Only
        # the deterministic criteria gate stopped that from reading as
        # success (2026-07-30 toy run, $2.24, zero Generator sessions).
        if not all_tickets:
            event("escalate", detail=(
                "Plan.md has no ticket the driver can parse -- refusing "
                "to report this as a finished plan. Expected headings of "
                "the form `### Phase 1, Step 1: Title`."))
            return
        if not todo:
            event("all_tickets_done")
            st["phase"] = "final_eval"
            save(STATE, st)
            return
        tid, title, body = todo[0]
        st["iteration"] += 1
        st["current_ticket"] = tid
        save(STATE, st)
        event("iteration", detail=f"{tid}: {title}", n=st["iteration"])

        verdict, v = "ESCALATE", {"reason": "no attempt completed"}
        # v8.1.16: the cap is adjudicated, not merely hit. `range(1, 4)`
        # ended a ticket whose three attempts had each fixed a real,
        # precisely diagnosed defect and were converging -- the human
        # said "try again" an hour later and attempt 4 passed
        # (journal/from-aibench-retro-20260902.md, problem 4). A stop
        # has been adjudicated since 8.1.15; a cap now takes the same
        # route ONCE, and a RETRY verdict buys exactly one more attempt.
        attempt, max_attempts, extended = 0, 3, False
        # 8.2.2: the count and the rejecting verdict live in the state
        # file. As locals, a driver restart gave the ticket three fresh
        # attempts and dispatched "attempt 1" with no word of why the
        # last one was rejected.
        kept = st.get("attempt") or {}
        if kept.get("ticket") == tid:
            attempt, max_attempts = kept["n"], kept["max"]
            extended = kept["extended"]
            v = {"reason": kept.get("reason", ""),
                 "evidence": kept.get("evidence", [])}
        trial_fails = 0               # v8.1.19 (B11): identical relaunches
        while attempt < max_attempts:                     # RETRY <= 3 (+1)
            attempt += 1
            if attempt > 1:
                st["attempt"] = {
                    "ticket": tid, "n": attempt - 1, "max": max_attempts,
                    "extended": extended,
                    "reason": str(v.get("reason", "")),
                    "evidence": list(v.get("evidence") or [])}
                save(STATE, st)
            # v8.1.6: a retry carries WHY. The dispatch used to be the
            # ticket body and nothing else, so attempt 2 was byte-for-byte
            # the prompt that had just failed -- which can only help when
            # the fault is nondeterministic. On 2026-07-31 the fault was a
            # stale artifact the ticket never mentions, and all three
            # attempts correctly concluded there was nothing to do. Without
            # this, `RETRY <= 3` is a budget line item, not a mechanism.
            prior = "" if attempt == 1 else (
                f"\n\nThis is attempt {attempt}. The previous attempt was "
                f"REJECTED:\n  reason: {v.get('reason', '')}\n  evidence:\n"
                + "".join(f"    - {e}\n"
                          for e in v.get("evidence", []) or ["(none)"])
                + "Fix THAT. If nothing inside this ticket's Boundary can "
                  "fix it, stop and report per your instructions rather "
                  "than repeating work that already passed.")
            # v8.1.5: `ticket-`, not `trial-`. The driver used to hand
            # the Generator the very path run_trial reopens "w" for the
            # trial, so on an experiment ticket the Generator's own run
            # output was destroyed by the trial that followed it.
            before = tree_fingerprint()
            dispatched = time.time()
            rep = claude(st, "generator",
                         f"Execute this ticket per your instructions:\n\n"
                         f"{body}\n\nTicket log: logs/ticket-"
                         f"{st['iteration']}.log\nRed log: logs/tdd-red-"
                         f"{red_log_n(st, tid)}.log -- tee the Test "
                         f"Contract's FIRST run, before you implement, "
                         f"to it; on a ticket with a Test Contract the "
                         f"output gate requires it." + prior
                         + carry_text(st) + goal_constraints(),
                         boundary_arg(body))
            wrote_nothing = tree_fingerprint() == before
            if st.get("session_died"):
                # v8.1.19: a session that never ran is not an attempt.
                # It used to fall through to the output gate ("the Run
                # Command left no log"), be RETRIED, consume the attempt
                # cap, kill a dead adjudicator and escalate -- 12
                # output-gate RETRYs on sessions that never ran in one
                # deployment (journal/retro-20261015-cross-project.md,
                # B3). claude() has already waited out a connectivity
                # outage by now (network_wait); what is left is a
                # session that could not be bought at all.
                attempt -= 1
                v = {"verdict": "ESCALATE",
                     "reason": "infrastructure: the generator session "
                               "could not be dispatched -- "
                               + str(st.get("session_died_why", ""))
                               + ". Not an attempt: nothing ran and "
                                 "nothing was judged. Restart the driver "
                                 "when the API is reachable.",
                     "evidence": []}
                ledger_append(
                    {"ts": now(), "iteration": st["iteration"],
                     "ticket": tid, "attempt": attempt,
                     "verdict": "ESCALATE", "reason": v["reason"],
                     "evidence": [], "session_died": True})
                verdict = "ESCALATE"
                break
            if reported_stop(rep):
                # v8.1.4: still the last 400 characters -- the reason is
                # at the end of a stop report -- but cut at a word
                # boundary. The raw slice opened mid-word ("generator
                # stopped: t those literal bac"), which reads as
                # corruption in the one event that requires a human.
                tail = rep[-400:]
                if len(rep) > 400:
                    tail = tail.split(" ", 1)[-1]
                # v8.1.15: adjudicated, not auto-escalated -- see
                # adjudicate_stop(). RETRY re-enters the attempt loop, so
                # the next dispatch carries what the Generator missed
                # (the v8.1.6 retry-carries-why mechanism); REPLAN and
                # ESCALATE take the post-loop routing every other verdict
                # takes, so a replan is gated and ledgered identically.
                v = adjudicate_stop(st, tid, tail.strip())
                ledger_append(
                    {"ts": now(), "iteration": st["iteration"],
                     "ticket": tid, "attempt": attempt,
                     "verdict": v.get("verdict"),
                     "reason": v.get("reason"),
                     "evidence": v.get("evidence", []),
                     "stopped": True})
                verdict = v.get("verdict")
                if verdict == "RETRY" and attempt < max_attempts:
                    event("retry", detail=f"{tid} attempt {attempt}: "
                          + str(v.get("reason", "")))
                    continue
                break
            trial_ok = run_trial(tid, body, st, cfg, attempt)
            scored = score_experiment(cfg, st)              # preview.16

            # ---- deterministic criteria gate (free; every iteration) --
            _, crit = check_criteria(cfg)
            # v8.1.12: a criterion whose owner has not run is not yet
            # evidence -- it is whatever happens to sit at that path.
            # See criteria_due().
            due = criteria_due(cfg, plan_text, tid)
            prev_green = green_set(st)
            now_green = {crit_key(r) for r, (d, _o) in zip(crit, due)
                         if d and r["ok"]}
            pending = {crit_key(r) for r, (d, _o) in zip(crit, due) if not d}
            # A REPLAN can move ownership, so a green criterion can turn
            # pending. Subtracting them keeps that from reading as a
            # regression, which would RETRY a ticket for a plan edit.
            regressed = sorted(prev_green - now_green - pending)
            first_green = sorted(now_green - prev_green)
            st["criteria_green"] = sorted(now_green)
            save(STATE, st)
            for r, (d, o) in zip(crit, due):
                event("criterion", detail=criteria_line(r) if d
                      else pending_line(r, o))
            if first_green:
                event("first_green", detail=", ".join(first_green))

            # v8.1.16: the OUTPUT GATE -- free, before any audit is
            # bought. See output_gaps().
            gaps = output_gaps(body, tid, st["iteration"], dispatched,
                               crit, due, red_log_n(st, tid)) \
                if trial_ok else []
            if not trial_ok:
                trial_fails += 1
                if trial_fails >= 2:
                    # v8.1.19 (B11): the second identical death is
                    # adjudicated, not relaunched (Protocol #5 is for
                    # nondeterministic deaths; JEV loop 3 relaunched a
                    # vLLM OOM verbatim for nothing).
                    tails = []
                    for a in range(1, attempt + 1):
                        lg = ROOT / "logs" / f"trial-{st['iteration']}-{a}.log"
                        if lg.exists():
                            tails.append(f"attempt {a} ({lg.name}):\n"
                                         + "\n".join(lg.read_text(
                                             errors="ignore")
                                             .splitlines()[-30:]))
                    v = adjudicate_stop(st, tid, "\n\n".join(tails)
                                        or "(no trial logs on disk)",
                                        cap=trial_fails, trial=True)
                    v.setdefault("evidence", [])
                else:
                    v = {"verdict": "RETRY",
                         "reason": "trial did not complete "
                                   "(see events.jsonl / monitor)",
                         "evidence": [criteria_line(r) for r in crit]}
            elif gaps:
                event("output_gate", detail=f"{tid} attempt {attempt}: "
                      + "; ".join(gaps))
                v = {"verdict": "RETRY",
                     "reason": "output gate: the ticket's own outputs "
                               "are not on disk -- " + "; ".join(gaps),
                     "evidence": [criteria_line(r) for r in crit]}
            elif regressed:
                # A criterion that was green went red. No model opinion
                # required -- that is a regression, full stop.
                v = {"verdict": "RETRY",
                     "reason": "criteria regression: "
                               + ", ".join(regressed),
                     "evidence": [criteria_line(r) for r in crit
                                  if crit_key(r) in regressed]}
                event("regression", detail=", ".join(regressed))
            else:
                cadence = cfg.get("evaluation_cadence", "milestone")
                # v8.1.6: `final-pass` no longer defers the audit of a
                # criterion that just went green. The moment a criterion
                # first reads green is the moment provenance is worth
                # paying for -- on 2026-07-31 three of six went green at
                # iteration 3 on a unit-test fixture, and the only LLM
                # audit the whole loop bought was at iteration 8, five
                # committed tickets later. One extra audit, at the one
                # iteration where it could have caught it.
                # v8.1.20 (R3): a ticket may defer its own audit with
                # `**Audit:** deferred` -- a no-code Trial ticket on a
                # proven harness, where 19 per-ticket audits in one
                # deployment all read PASS and found nothing. First-green
                # and final audits are never deferred; the v8.1.16 output
                # gate already checked this ticket's outputs, log and
                # owned criteria for free.
                deferred = field(body, "Audit").strip().lower() == "deferred"
                # 8.1.21: the Planner marked one ticket in 20 loops. The
                # driver can see the condition itself -- a Trial ticket
                # whose Generator changed nothing re-ran a harness --
                # and first green / final pass are still never deferred
                # (journal/from-opd-pipe-retro-20261025.md, problem 6).
                auto = bool(field(body, "Trial").strip()) and wrote_nothing
                # preview.3 (P1): `milestone`, the new default, audits a
                # ticket only where an error starts to cost -- it ran a
                # trial or writes a criterion's evidence, the NEXT ticket
                # launches a trial, or the Planner wrote `Audit:
                # required` -- and the milestone audit covers every
                # ticket deferred since the last one. twaiOcrV2's first
                # experiment: a 7-minute audit after each 2-minute
                # ticket, setup and library code alike.
                # preview.16: so is the ticket that filled the directory
                # the ruler scores -- a bar no Boundary owns, missed, met
                # nobody who could replan before the final gate ended it.
                later = not scored and not milestone_ticket(
                    cfg, plan_text, todo, tid, body)
                red = [criteria_line(r) for r, (d, _o) in zip(crit, due)
                       if d and not r["ok"] and r["actual"] is not None]
                # preview.13: a run's one audit is of provenance, at the
                # end -- nothing is built on a ticket of it in between.
                a_run = unit_kind(cfg) == "run"
                if a_run or (
                        (cadence == "final-pass" or deferred or auto
                         or (cadence == "milestone" and later))
                        and len(todo) > 1 and not first_green):
                    st.setdefault("unaudited", []).append(
                        {"ticket": tid, "base": sh("git rev-parse HEAD")
                         .stdout.strip()})
                    # v8.1: "deferred" no longer means unchecked. The
                    # deterministic gate above ran, the Generator's own
                    # TDD ran, and a regression would have blocked here.
                    v = {"verdict": "PASS",
                         "reason": "deterministic gate clean; LLM audit "
                                   + ("deferred to the closing audit "
                                      "(the owner's run)" if a_run else
                                      "deferred to final pass (Audit: "
                                      "deferred)" if deferred else
                                      "deferred to final pass (Trial "
                                      "re-run, no code change)" if auto
                                      else "deferred to final pass"),
                         "evidence": [criteria_line(r) for r in crit]}
                else:
                    evaluator_verdict(
                        st, "Mode 2 -- evaluation. Audit the latest work "
                           f"for ticket '{tid}' against Plan.md and "
                           "Experiment.md per your instructions. The diff is "
                           "`git diff HEAD`. You MUST execute, not just "
                           "read: run the tests and the Run Command and "
                           "paste their real output as evidence."
                           + unaudited_text(st)
                           + (f" These criteria read RED after it: "
                              f"{'; '.join(red)}. One still red after the "
                              f"last ticket ends the experiment: say "
                              f"whether a fix, a replan or an outcome the "
                              f"contract pre-registered follows."
                              if red else "")
                           + (f" These criteria went green for the FIRST "
                              f"time in this iteration: "
                              f"{', '.join(first_green)} -- prove each "
                              f"number was EARNED by the harness this "
                              f"ticket built, not left behind by a test "
                              f"fixture, a stale artifact or a default "
                              f"output path." if first_green else "")
                           + carry_text(st, audit=True)
                           + " Write Evaluation.md and verdict.json.",
                        tier="" if first_green else "audit",
                        point="first_green" if first_green
                        and is_counted(cfg) else "")
                    # v8.1.13: name which of the two it was. Both dead
                    # sessions and a live session that wrote no verdict
                    # arrive here, and they need different human moves:
                    # the first leaves the ticket's work intact and
                    # unjudged, the second is a protocol failure.
                    v = load(VERDICT, {
                        "verdict": "ESCALATE",
                        "reason": ("evaluator session died twice without "
                                   "output (see events.jsonl) -- the "
                                   "ticket's work is intact and UNJUDGED; "
                                   "nothing about the result was decided"
                                   if st.get("session_died")
                                   else "missing verdict.json")})
                    absorb_carry(st, v, tid)
                    if v.get("verdict") == "PASS":
                        st["unaudited"] = []
            # v8.1.6: a Generator that changed nothing, TWICE, is a
            # protocol failure and not a retryable one. Attempt 1 is
            # forgiven -- attempt 2 carries the verdict it never saw, so
            # it has genuinely new input. A no-op AFTER that feedback
            # means the worker read why it failed and still could not
            # act, which is a human's problem, and attempt 3 would only
            # buy a third identical session plus its audit. Skipped when
            # the trial itself failed: relaunching an unchanged config is
            # exactly what that RETRY is for. Decided before the ledger
            # is written, so the record says what the driver actually did.
            #
            # v8.1.16: ALSO skipped when the output gate is what failed.
            # A Generator that abandoned a long Run Command -- a Bash
            # call is capped at 600 s, and the agentRl loops lost eight
            # 20-35 minute runs that way -- changed nothing because the
            # run never finished, not because it read the verdict and
            # could not act. "Change nothing, run it again" is exactly
            # the retry an abandoned run needs
            # (journal/from-agentrl-retro-20260902.md, problems 3 and
            # 9). The cap still bounds it, and the cap is adjudicated.
            if v.get("verdict") == "RETRY" and wrote_nothing and trial_ok \
                    and attempt > 1 and not gaps:
                event("no_op_session", detail=f"{tid} attempt {attempt} "
                      "wrote nothing -- not retrying an identical session")
                v = {"verdict": "ESCALATE",
                     "reason": f"generator changed nothing on attempt "
                               f"{attempt} after being told: "
                               + str(v.get("reason", "")),
                     "evidence": v.get("evidence", [])}
            ledger_append(
                {"ts": now(), "iteration": st["iteration"], "ticket": tid,
                 "attempt": attempt, "verdict": v.get("verdict"),
                 "reason": v.get("reason"),
                 "evidence": v.get("evidence", []),
                 "criteria": crit})

            verdict = v.get("verdict")
            if verdict == "RETRY":
                if attempt < max_attempts:
                    event("retry", detail=f"{tid} attempt {attempt}: "
                          + str(v.get("reason", "")))
                    continue
                if not extended:
                    rows = [f"attempt {r.get('attempt')}: "
                            f"{r.get('verdict')} -- {r.get('reason', '')}"
                            for r in ledger_rows()
                            if r.get("iteration") == st["iteration"]]
                    v = adjudicate_stop(st, tid, "\n".join(rows),
                                        cap=attempt)
                    ledger_append(
                        {"ts": now(), "iteration": st["iteration"],
                         "ticket": tid, "attempt": attempt,
                         "verdict": v.get("verdict"),
                         "reason": v.get("reason"),
                         "evidence": v.get("evidence", []),
                         "cap_adjudicated": True})
                    verdict = v.get("verdict")
                    if verdict == "RETRY":
                        extended, max_attempts = True, max_attempts + 1
                        event("retry", detail=f"{tid} attempt {attempt}: "
                              f"cap extended once by adjudication -- "
                              + str(v.get("reason", "")))
                        continue
            break
        if st.pop("attempt", None) is not None:
            save(STATE, st)

        if verdict == "PASS":
            unmarked = plan.read_text()      # restored if the commit fails
            plan.write_text(mark_done(unmarked, tid))
            sha = git_commit(
                f"feat(loop): {tid} {title}\n\n"
                f"verdict: PASS -- {v.get('reason', '')}\n"
                f"evidence: {v.get('evidence', [])}\n"
                f"iteration {st['iteration']}; see ledger.jsonl")
            if not sha:
                # v8.1.2: a PASS whose work never reached git is not a
                # PASS. Leave the ticket runnable and stop.
                plan.write_text(unmarked)
                event("escalate", detail=f"{tid} verdict PASS but nothing "
                      "was committed -- see commit_failed")
                return
            event("ticket_done", detail=f"{tid} @ {sha}")
            if pause_requested() == tid or st.get("pause_after") == tid:
                # v8.1.19: the pause the user asked for, at the one
                # boundary where nothing is half-done (see `pause-after`
                # in main()). Consumed on firing, so `start` resumes.
                # 8.1.21: read from the flag file; the state key is the
                # pre-8.1.21 shape, still honoured.
                pause_flag().unlink(missing_ok=True)
                st.pop("pause_after", None)
                save(STATE, st)
                event("paused", detail=f"after {tid} as requested -- "
                                       f"phase stays iterate; `start` "
                                       f"resumes with the next ticket")
                return
        elif verdict == "REPLAN":
            st["replans"] = st.get("replans", 0) + 1
            # v8.1.5: say so. Every other consequential transition emits
            # -- retry, trial_killed, regression, ticket_done, escalate,
            # goal_reached -- but the most expensive one the driver makes
            # (discard the plan, buy a fresh Planner AND a second
            # contract review) left only an approval_request whose gate
            # string happened to read "replan". phase_status() renders
            # events, so a replan was invisible to the one person paying
            # for it (first experiment run, 2026-07-30).
            event("replan", detail=str(v.get("reason", "")),
                  n=st["replans"], ticket=tid)
            git_commit(f"wip(loop): {tid} before replan "
                       f"#{st['replans']} -- {v.get('reason', '')}")
            st["phase"] = "plan"
            save(STATE, st)
            phase_plan(cfg, st, v.get("reason", ""))
            review_plan(cfg, st)
            auto_gate(st, "replan")
            gate_cleared(cfg, st, f"replan #{st['replans']} approved")
            st["phase"] = "iterate"
            save(STATE, st)
        else:                                             # ESCALATE/fail
            git_commit(f"wip(loop): {tid} stopped -- "
                       f"{v.get('reason', 'failed after 3 attempts')}")
            event("escalate", detail=f"{tid}: {v.get('reason', '')}",
                  **escalation_kind(v))
            return


def final_prompt(cfg: dict, st: dict) -> str:
    kind = unit_kind(cfg)
    diff = (f"`git log {st['base'][:12]}..HEAD`, `git diff "
            f"{st['base'][:12]}..HEAD`" if st.get("base")
            else "`git log`, the commits since this unit's `plan(loop):`")
    if kind == "change":
        return (
            "Mode 2 -- CLOSING audit of the owner's change. No review read "
            "its plan: you are the first to hold the whole of it against "
            "what the owner said. Their words are in Experiment.md; "
            f"everything it changed is {diff}. Audit the DIFF by "
            "executing: run the tests; run `bash scripts/example.sh` if "
            "it exists and open views/example.html; exercise what changed "
            "with real inputs. Look for: the owner's words not done, or "
            "done differently with nothing in Plan.md saying so; a "
            "`decided` row of Design.md the diff contradicts; a change "
            "neither their words nor the plan accounts for; a test "
            "deleted, skipped or weakened; behaviour the diff changed "
            "with no test; a secret; the example or its page no longer "
            "showing a stage the diff touched. PASS when the change is "
            "what the owner asked for and it works.")
    if kind == "run":
        return (
            "Mode 2 -- CLOSING audit of the owner's run. The criteria "
            "gate already PASSED and no ticket of it was audited: audit "
            "PROVENANCE. Did THIS tree produce every output the criteria "
            "count -- the trial log against the records, the count "
            "against the inputs the owner named, timestamps inside the "
            f"trial? Did any tracked file change ({diff}: a run changes "
            "none)? Was every input attempted, and each failure counted "
            "rather than dropped? Any secret in results or logs? Execute "
            "to verify. Whether the outputs are GOOD is the owner's to "
            "judge: do not PASS or fail on quality, say what you saw.")
    return ("Mode 2 -- FINAL evaluation of the whole loop. The "
            "deterministic criteria gate already PASSED, so do not "
            "re-check thresholds: audit PROVENANCE instead. Was each "
            "metric actually produced by the harness it claims, or could "
            "it have been hand-written? Do harness versions, sample "
            "counts and configs corroborate it? Any secret leaked into "
            "results or logs? Anything in the history the plan never "
            "asked for? Execute to verify.")


def phase_final(cfg: dict, st: dict) -> None:
    """Deterministic gate first, LLM provenance audit second.

    Order matters: if the numbers are not on disk there is nothing for
    an Evaluator to have an opinion about, and no reason to pay for one.
    """
    end_check()                                             # preview.12
    score_experiment(cfg, st)
    ok, crit = check_criteria(cfg)
    if not crit and unit_kind(cfg) == "change":             # preview.13
        ok = True       # no bar of its own: done is the audit below
    for r in crit:
        event("criterion", detail=criteria_line(r))
    if not ok:
        event("escalate", detail="final criteria gate failed: "
              + "; ".join(criteria_line(r) for r in crit if not r["ok"]))
        save(STATE, st)
        return

    with closing_audit():
        evaluator_verdict(
            st, final_prompt(cfg, st)
            + carry_text(st, audit=True)
            + " Write Evaluation.md and verdict.json.")
    v = load(VERDICT, {})
    absorb_carry(st, v, "final audit")          # 8.2.6: resolved, backlog
    if v.get("verdict") == "PASS":
        event("experiment_passed", detail=v.get("reason", ""),
              evidence=v.get("evidence", []))
        st["phase"] = "done"
    else:
        event("escalate", detail="final eval: "
              + v.get("reason", "no usable verdict.json"),
              **escalation_kind(v))
    save(STATE, st)


# ---------- the loop's own record --------------------------------------

FEEDBACK_BLOCK = """## Sign-off
Experiments are not signed off one by one: the goal is, in its final
evaluation packet (journal/goal-*.md).
"""


def journal_path(cfg: dict, st: dict) -> Path:
    stamp = re.sub(r"[^0-9]", "", str(st.get("started", "")))[:14] \
        or "00000000000000"
    return (ROOT / "journal" /
            f"{stamp[:8]}-{stamp[8:14]}-{cfg.get('type', 'loop')}.md")


def time_lines(st: dict, hours: float, cal: float) -> list:
    """Where this loop's time went, for the journal's Outcome.

    8.3.2: GPU idle was worked out by hand in one retro (opd-pipe, 20
    loops: trials 68.5 h of 126.4 h runtime) and never again. Runtime is
    split into trials and the sessions that run outside them -- the
    Monitor runs during a trial, so it is not counted twice -- and the
    calendar beyond runtime into gates and the driver being down.
    """
    trial = st.get("trial_hours", 0.0)
    roles = st.get("roles", {})
    sess = {r: roles.get(r, {}).get("minutes", 0.0) / 60
            for r in list(ROLES) + list(MODEL_TIERS) if r != "monitor"}
    other = max(0.0, hours - trial - sum(sess.values()))
    busy = f" ({100 * trial / hours:.0f} % of runtime)" if hours else ""
    parts = " · ".join(f"{r} {h:.1f}h" for r, h in sess.items()
                       if h >= 0.05)
    gate = st.get("gate_hours", 0.0)
    down = max(0.0, cal - hours - gate)
    out = [f"- time: trials held the GPU {trial:.1f}h{busy}; outside "
           f"trials: {parts or 'no sessions'}"
           + (f" · driver {other:.1f}h" if other >= 0.05 else ""),
           f"- not running: gates {gate:.1f}h · driver down {down:.1f}h"]
    g = st.get("gpu_util") or {}
    if g.get("n"):
        out.append(f"- GPU utilisation during trials: mean "
                   f"{g['sum'] / g['n']:.0f} % over {g['n']} sample(s)")
    return out


def write_journal(cfg: dict, st: dict) -> Path:
    """Write this loop's Tier-1 journal record. Overwrites its own file.

    v8.1.6. CLAUDE.md and governance.md section 6 both said the driver
    appends a loop record; `grep -n journal loop.py` returned comments
    and one reminder string. The 2026-07-31 retro survived only because
    the control tower hand-wrote 260 lines -- a loop run without one
    would have left the ledger and nothing else.

    Called from a `finally`, so it runs on EVERY terminal exit including
    an escalation and a crash. Writing only on `done` would have missed
    that run entirely, and the loops that most need a record are exactly
    the ones that do not finish. The record is a projection of
    ledger.jsonl + loop-state.json, so rewriting it on resume is
    correct; the user's Feedback block is the one part carried over.
    """
    path = journal_path(cfg, st)
    path.parent.mkdir(parents=True, exist_ok=True)
    feedback = FEEDBACK_BLOCK        # 8.4.0-preview: the goal is signed off

    rows = []
    if LEDGER.exists():
        for line in LEDGER.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    plan = ROOT / "Plan.md"
    tick = list(tickets(plan.read_text())) if plan.exists() else []
    _, crit = check_criteria(cfg)
    hours = wall_hours(st)
    # v8.1.9: calendar age alongside metered runtime, so `calendar -
    # runtime` names the loop's HUMAN latency. The 2026-08-02 retro's
    # headline complaint was "too many human interruptions" and the
    # record carried no number for it -- 0.9h of driver runtime says
    # nothing about the seven times a person had to be fetched. Measured
    # to the last event on disk, never to `now`, for the same reason
    # wall_hours(live=False) is: a finished loop's record must not grow
    # while it sits there.
    last = EVENTS.stat().st_mtime if EVENTS.exists() else 0.0
    cal = max(0.0, (last - st.get("started_epoch", last)) / 3600)
    b = cfg.get("budgets", {})
    # v8.1.16: `hook_denials` joins the list -- the driver had emitted
    # the event since 8.1.9 and this filter dropped it, so the retro's
    # primary artifact was blind to the framework's most frequent defect
    # and ~90 denials across nine loops were counted by hand
    # (journal/from-aibench-retro-20260902.md, problem 2). The other
    # additions are the transitions a retro reads first: a stop's
    # adjudication, a trial that died on its own, a review cut short, a
    # Monitor kill the driver overruled, and the user's own notes.
    # v8.1.18: `approval_waiting` and `wip_committed` join it -- a gate
    # that waited 14 h left no trace of whether the 4-hour nudge fired
    # (NVFP4 L5, L11; journal/retro-20261015-cross-project.md, C1).
    notable = ("escalate", "replan", "regression", "no_op_session",
               "first_green", "trial_killed", "commit_failed",
               "plan_rejected", "experiment_passed", "session_died",
               "hook_denials", "stop_adjudicated", "trial_failed",
               "monitor_overruled",
               "output_gate", "note", "approval_waiting", "wip_committed",
               # v8.1.19
               "criteria_amended", "criteria_amendment_refused",
               "network_wait", "network_restored", "network_wait_exhausted",
               "preflight_skipped", "paused", "verdict_missing",
               "deadline_exceeded", "template_drift",
               # 8.1.21
               "approval_needs_human", "carry", "pause_requested",
               # 8.2.6
               "carry_resolved", "backlog", "core_doc_oversize",
               # 8.2.8
               "audit_restored",
               "git_restored")                             # preview.7
    evs = []
    # v8.1.18: a STREAK of `session_died` is one line with a count and a
    # time window. A 37-minute DNS outage wrote 50 identical lines into
    # one record, burying the three events that mattered (DF M0;
    # journal/retro-20261015-cross-project.md, C2).
    streak = None                 # [first ts, last ts, count, detail]

    def flush() -> None:
        if not streak:
            return
        first, last, n, detail = streak
        when = f"`{first}`" if n == 1 else f"`{first}`–`{last}` ×{n}"
        evs.append(f"- {when} **session_died** — {detail}")
    # v8.1.19 (C4): what every retro had to count by hand -- Monitor
    # polls and how many said anything, each trial's wall time.
    polls = non_healthy = 0
    esc_kinds = {}                       # 8.2.4
    trials = []
    if EVENTS.exists():
        for line in EVENTS.read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = e.get("event")
            if kind == "monitor":
                polls += 1
                non_healthy += str(e.get("detail", "")) == "INTERVENE"
            elif kind == "escalate":
                k = e.get("escalation") or "unlabelled"
                esc_kinds[k] = esc_kinds.get(k, 0) + 1
            elif kind == "trial_done":
                trials.append(f"- `{str(e.get('ts', ''))[11:19]}` "
                              + str(e.get("detail", "")))
            if kind not in notable:
                continue
            ts = str(e.get("ts", ""))[11:19]
            if e["event"] == "session_died":
                if streak:
                    streak[1], streak[2] = ts, streak[2] + 1
                else:
                    streak = [ts, ts, 1, str(e.get("detail", ""))]
                continue
            flush()
            streak = None
            evs.append(f"- `{ts}` **{e['event']}** — "
                       + str(e.get("detail", "")))
        flush()

    out = [f"# Session Journal — loop ({cfg.get('type', '?')}) — "
           f"{st.get('started', '?')}", "",
           "_Driver-written and rewritten on every driver exit. Only the "
           "`## Feedback` block survives a rewrite; put anything else "
           "you want kept in that block._", "",
           "## Request", cfg.get("words") or cfg.get("goal", "(no goal)"),
           "", "## Outcome",
           f"- framework: {framework_label()}",            # v8.1.20
           ] + ([f"- unit: the owner's {unit_kind(cfg)} -- no Strategist, "
                 f"no contract review; the deterministic gate and the "
                 f"closing audit"] if unit_kind(cfg) != "question" else []
                ) + [
           f"- phase at exit: **{st.get('phase', '?')}**"
           + (f" (ticket {st['current_ticket']})"
              if st.get("current_ticket") else ""),
           f"- iterations: {st.get('iteration', 0)}"
           f" / {b.get('max_iterations', '-')}"
           f" · replans: {st.get('replans', 0)}"
           f" / {b.get('max_replans', '-')}",
           f"- spend: ${st.get('spent_usd', 0.0):.2f}"
           f" / {b.get('max_usd', '-')} · driver runtime: {hours:.1f}h"
           f" / {b.get('max_wall_hours', '-')}",
           f"- elapsed: {cal:.1f}h calendar — {max(0.0, cal - hours):.1f}h"
           f" of it waiting on a human",
           # v8.1.19 (C4)
           f"- gpu-hours: {st.get('gpu_hours', 0.0):.2f}"
           f" / {b.get('max_gpu_hours', '-')}",
           ] + time_lines(st, hours, cal) + [
           f"- contract review: {len(st.get('review_log', []))} round(s)"
           f" bought, {st.get('review_rounds', 0)} of them re-reviews"
           f" after a REVISE",
           f"- trial checks: {polls} poll(s) · {non_healthy} kill(s) "
           f"on stall or kill_on",
           f"- escalations: {sum(esc_kinds.values())}"
           + (" (" + " · ".join(f"{k} {n}" for k, n in
                                 sorted(esc_kinds.items())) + ")"
              if esc_kinds else ""), "",
           "```"] + role_table(cfg, st, live=False) + ["```", ""]
    if trials:
        out += ["## Trials (wall time per launch — size the next "
                "Deadline from these)"] + trials + [""]
    if tick:
        out += ["## Tickets"] + [
            f"- [{'x' if d else ' '}] {i} — {t}" for i, t, _, d in tick
        ] + [""]
    out += ["## Criteria (deterministic gate, as last read)"] + [
        f"- `{criteria_line(r)}`" for r in crit] + [""]
    if rows:
        out += ["## Iterations (ledger.jsonl)", "",
                "| it | ticket | try | verdict | reason |",
                "|---|---|---|---|---|"] + [
            f"| {r.get('iteration')} | {r.get('ticket')} | "
            f"{r.get('attempt')} | {r.get('verdict')} | "
            # v8.1.18: 400, not 120 -- every REPLAN reason in two
            # records ended mid-sentence (DF; retro-20261015, C2).
            + str(r.get("reason", "")).replace("|", "/")[:400] + " |"
            for r in rows] + [""]
    if evs:
        out += ["## Notable events"] + evs + [""]
    left = st.get("backlog") or []                 # 8.2.6
    if left:                                       # preview.7: all kinds
        out += ["## Backlog (fact -> Known, question -> Open at the "
                "close-out; debt stays here)"] \
            + [f"- [{backlog_kind(b['line'])[0]}] {b['line']} ({b['from']})"
               for b in left] + [""]
    stuck = st.get("carry") or []
    if stuck:
        out += ["## Carried, never resolved (to Open at the close-out)"] \
            + [f"- [{c.get('id', '?')}] {c['line']} ({c['from']})"
               for c in stuck] + [""]
    out += ["## Full trace",
            "journal/traces/ — auto-archived by the SessionEnd hook "
            "(Claude Code only).", "", feedback.rstrip() + "\n"]
    path.write_text("\n".join(out))
    return path


# ---------- close: the loop is not over until it is closed -------------

EPHEMERAL = ("Plan.md", "Triage.md", "Evaluation.md", "verdict.json",
             "Experiment.md", "strategy.json", "ledger.jsonl",
             "loop-state.json", "events.jsonl")
# What an experiment leaves in journal/raw/<record>/ (A8: its own spec
# travels with its record, not into Architecture.md).
EXPERIMENT_RAW = ("Experiment.md", "Plan.md", "Evaluation.md",
                  "ledger.jsonl", "events.jsonl")


def keep_raw(raw: Path, names, rename=None) -> list:
    """Copy files into journal/raw/<record>/ and stage them by name, past
    .gitignore (8.2.2: an unanchored `events.jsonl` pattern skipped them).
    Returns what was kept."""
    kept = []
    for f in names:
        src = ROOT / f
        if src.exists():
            raw.mkdir(parents=True, exist_ok=True)
            dst = raw / ((rename or {}).get(f, f))
            shutil.copy(src, dst)
            kept.append(str(dst.relative_to(ROOT)))
    if kept:
        sh("git add -f -- " + " ".join(shlex.quote(k) for k in kept))
    return kept


def remove_ephemeral() -> list:
    removed = []
    for f in EPHEMERAL:
        q = ROOT / f
        if q.exists():
            q.unlink()
            removed.append(f)
    if APPROVALS.exists():
        for f in list(APPROVALS.glob("*.approved")) + [pause_flag(),
                                                       end_flag()]:
            if f.exists():
                f.unlink()
        try:
            APPROVALS.rmdir()
        except OSError:
            pass
    return removed


# ---------- where the loop actually lives ------------------------------

def rebind(root: Path) -> None:
    """Point the module's paths at `root`."""
    global ROOT, STATE, LEDGER, EVENTS, VERDICT, APPROVALS, MANIFEST
    global GOAL_MD, EXPERIMENT, STRATEGY, GSTATE, FINDINGS
    ROOT = root
    GOAL_MD, EXPERIMENT = root / "Goal.md", root / "Experiment.md"
    STRATEGY, GSTATE = root / "strategy.json", root / "goal-state.json"
    FINDINGS = root / "Findings.md"
    STATE, LEDGER = root / "loop-state.json", root / "ledger.jsonl"
    EVENTS, VERDICT = root / "events.jsonl", root / "verdict.json"
    APPROVALS = root / "approvals"
    MANIFEST = root / ".claude" / "driver" / "manifest.json"


def find_loop() -> Path:
    """Resolve which tree holds the running loop, for status/approve.

    v8.1.2c: `start` runs in the PRIMARY tree but the loop runs in a
    worktree, so `status` and `approve` typed where you just ran `start`
    found no state. status said "Nothing has run in this tree yet" while
    a driver was running ten metres away, and approve would have written
    its flag into a tree nobody was watching -- a silent no-op, which is
    the failure mode this release keeps deleting. Resolve it rather than
    expecting the user to track which tree they are in.
    """
    if GSTATE.exists() or STATE.exists():
        return ROOT
    lines = sh("git worktree list --porcelain").stdout.splitlines()
    found = [Path(ln.split(" ", 1)[1]) for ln in lines
             if ln.startswith("worktree ")]
    found = [w for w in found if "cdd-panel-" not in str(w)   # preview.3
             and w != ROOT and ((w / "goal-state.json").exists()
                               or (w / "loop-state.json").exists())]
    if len(found) > 1:
        die("More than one worktree has a goal running:\n  "
            + "\n  ".join(str(w) for w in found)
            + "\n\n  cd into the one you mean.")
    return found[0] if found else ROOT


# ---------- init: this project's own defaults (8.3.0) ------------------

def clock_label() -> str:
    """Which clock the loop's timestamps are on, and where that came
    from -- printed at `start`, since the default is the machine's."""
    tz = clock_tz()
    if tz:
        return f"{tz.key} (.claude/cdd.json)"
    return f"{datetime.now().astimezone().tzname()} (system time zone; " \
           f"set \"timezone\" in .claude/cdd.json to fix it)"


def system_zone() -> str:
    """The machine's IANA zone name, or "" when it cannot be told."""
    cands = [os.environ.get("TZ", "").lstrip(":")]
    try:
        link = os.readlink("/etc/localtime")
        cands.append(link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link
                     else "")
    except OSError:
        pass
    try:
        cands.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    for c in cands:
        try:
            if c:
                ZoneInfo(c)
                return c
        except Exception:
            continue
    return ""


AGENTS_POINTER = ("This project runs Concept-Driven Development. Read "
                  "`CLAUDE.md` and `.claude/rules/*.md` before acting; "
                  "they bind every session, whichever CLI runs it.\n")


# 8.3.1: the order `init` asks in, roles then the audit tier.
INIT_MODEL_KEYS = ("strategist", "planner", "generator", "evaluator",
                   "evaluator_audit")
INIT_BUDGETS = (("max_iterations", "loop iterations"),
                ("max_wall_hours", "hours of driver runtime"))


def asks_allowed(argv: list) -> bool:
    """`init` interviews only a person at a terminal (not --yes)."""
    return "--yes" not in argv and sys.stdin.isatty()


def ask(question: str, default: str = "") -> str:
    """One `init` question. Enter keeps `default`; "-" answers ""."""
    try:
        got = input(f"  {question} [{default}]: " if default
                    else f"  {question}: ").strip()
    except EOFError:
        print()
        return default
    return "" if got == "-" else (got or default)


def positive_number(text: str):
    """`text` as a number > 0 (an int when whole), or None."""
    try:
        v = float(text)
    except ValueError:
        return None
    if not (math.isfinite(v) and v > 0):
        return None
    return int(v) if v == int(v) else v


def model_backends(models) -> list:
    """The CLIs these models (over the built-in defaults) would run on."""
    models = models if isinstance(models, dict) else {}
    out = []
    for key in INIT_MODEL_KEYS:
        role = key.split("_")[0]
        b = split_model(models.get(key) or models.get(role)
                        or DEFAULT_MODELS[role])[0]
        if b not in out:
            out.append(b)
    return out


def init_interview(cfg: dict, zone: str, tools: list) -> tuple:
    """Ask for every key of `.claude/cdd.json`; return (cfg, zone, tools).

    8.3.1: init wrote the time zone and nothing else, so a new user met
    `models`, `effort` and `budgets` only by reading the README and
    hand-editing JSON. Enter keeps what is shown. An answer equal to the
    built-in default is not written, so a later framework release can
    still move that default; "-" clears a value set earlier.
    """
    cfg = json.loads(json.dumps(cfg))
    print("Project defaults for .claude/cdd.json. Enter keeps the value "
          "in [brackets]; '-' clears one set earlier.")
    while True:
        zone = ask("time zone (IANA name: Asia/Taipei, Europe/Berlin, UTC; "
                   "'-' = the machine's)", zone)
        try:
            if zone:
                ZoneInfo(zone)
            break
        except Exception:
            print(f"    {zone!r} is not an IANA zone name")
    while True:
        got = [t.strip() for t in ask(
            f"CLIs your roles run on ({', '.join(BACKENDS)})",
            ",".join(tools)).split(",") if t.strip()]
        if got and all(t in BACKENDS for t in got):
            tools = got
            break
        print(f"    name one or more of: {', '.join(BACKENDS)}")

    models = dict(cfg.get("models") or {})
    effort = dict(cfg.get("effort") or {})
    print("  Models: a full Claude ID (claude-opus-5-5), or cursor:<model> / "
          "agy:<model> exactly as `agent --list-models` / `agy models` "
          "print it.")
    for key in INIT_MODEL_KEYS:
        role = key.split("_")[0]
        builtin = DEFAULT_MODELS.get(key, f"same as {role}")
        while True:
            m = ask(f"{key} model", models.get(key, builtin))
            if m in ("", builtin):
                models.pop(key, None)
                break
            if not model_problem(m):
                models[key] = m
                break
            print(f"    {model_problem(m)}")
        backend = split_model(models.get(key) or models.get(role)
                              or DEFAULT_MODELS[role])[0]
        if backend not in tools:
            tools.append(backend)
            print(f"    (added {backend} to the CLIs)")
        if backend == "cursor":         # Cursor's effort is in the model ID
            effort.pop(key, None)
            continue
        builtin = DEFAULT_EFFORT.get(key, f"same as {role}")
        while True:
            e = ask(f"{key} effort ({'/'.join(EFFORT_LEVELS)})",
                    effort.get(key, builtin))
            if e in ("", builtin):
                effort.pop(key, None)
                break
            if e in EFFORT_LEVELS:
                effort[key] = e
                break
            print(f"    one of: {', '.join(EFFORT_LEVELS)}")

    budgets = dict(cfg.get("budgets") or {})
    unmetered = [b for b in model_backends(models) if b not in METERED]
    print("  Budgets fill what an experiment contract leaves out (max_usd "
          "stays in each Goal.md and Experiment.md).")
    for k, what in INIT_BUDGETS:
        need = k == "max_iterations" and unmetered
        note = (f"; {'/'.join(unmetered)} report no cost, so a loop needs "
                f"it here or in its Experiment.md" if need else "")
        while True:
            got = ask(f"{k} -- {what}{note}", str(budgets.get(k, "")))
            if not got:
                budgets.pop(k, None)
                if need:
                    print("    left empty: every Experiment.md must set it")
                break
            v = positive_number(got)
            if v is not None:
                budgets[k] = v
                break
            print("    a number > 0")
    for k, v in (("models", models), ("effort", effort),
                 ("budgets", budgets)):
        if v:
            cfg[k] = v
        else:
            cfg.pop(k, None)
    cfg.pop("gate_remind_hours", None)      # 8.4.0-preview: no human gates
    set_or_drop(cfg, "language", ask(                       # preview.14
        "language you read -- Findings, records, summaries ('-' = "
        "whatever each role writes)", str(cfg.get("language") or "")))
    print("  What no agent session may touch, comma-separated (a Goal.md "
          "adds to these lists, never removes from them).")
    for k, what in (("forbid_read", "paths no agent may read"),
                    ("forbid_write", "paths no agent may write"),
                    ("forbid_text", "text no agent's call may contain")):
        set_or_drop(cfg, k, forbid_values(k, ask(
            f"{k} -- {what}", ",".join(cfg.get(k) or []))))
    return cfg, zone, tools


def set_or_drop(cfg: dict, key: str, value) -> None:
    if value:
        cfg[key] = value
    else:
        cfg.pop(key, None)


def forbid_values(key: str, raw: str) -> list:
    """A comma-separated answer as a list; "" and "-" are no list. A
    `forbid_text` entry keeps its spaces: `curl ` and `curl` are not
    the same string."""
    if raw.strip() in ("", "-"):
        return []
    return [x for x in (y if key == "forbid_text" else y.strip()
                        for y in raw.split(",")) if x.strip()]


def phase_init(argv: list) -> None:
    """`loop.py init [--timezone Z] [--tools claude,cursor,agy] [--yes]
    [--force]`

    Writes `.claude/cdd.json` (the project's defaults) and, for each
    non-Claude CLI named, the file that wires the authority hook into
    it, plus an AGENTS.md pointer to CLAUDE.md -- the file those CLIs
    read. An existing AGENTS.md is appended to, once.

    8.3.1, from walking it as a new user: at a terminal it asks for every
    key (init_interview; --yes or a pipe skips that); it UPDATES an
    existing cdd.json key by key -- --force had rewritten the file to the
    time zone alone, deleting the models and budgets set in it, and now
    only replaces a hook file or a cdd.json that does not parse; and it
    checks each CLI the way `start` will, so a missing `agy` or a logged-
    out `agent` shows up here, not at the first loop. A failed check
    still writes the files and exits 1.
    """
    def opt(name, default=""):
        return argv[argv.index(name) + 1] \
            if name in argv and argv.index(name) + 1 < len(argv) else default
    if os.environ.get("CDD_ROLE"):                          # preview.14
        die("`init` is the user's: it writes the project's defaults and "
            "what no agent may read. A loop role does not run it.")
    force = "--force" in argv
    cfg_path = ROOT / ".claude" / "cdd.json"
    cur = load(cfg_path, None) if cfg_path.exists() else {}
    if not isinstance(cur, dict):
        if not force:
            die(".claude/cdd.json does not parse. Fix it, or rerun with "
                "--force to start it afresh.")
        cur = {}
    zone = opt("--timezone") or str(cur.get("timezone") or "") \
        or system_zone()
    if zone:
        try:
            ZoneInfo(zone)
        except Exception:
            die(f"--timezone {zone!r} is not an IANA zone name")
    if "--tools" in argv:
        tools = [t for t in opt("--tools").split(",") if t]
    else:
        tools = ["claude"] + [
            b for b in HOOK_WIRING
            if (ROOT / HOOK_WIRING[b][0]).exists()
            or b in model_backends(cur.get("models"))]
    unknown = [t for t in tools if t not in BACKENDS]
    if unknown or not tools:
        die(f"--tools: unknown {', '.join(unknown) or '(none named)'} "
            f"(known: {', '.join(BACKENDS)})")
    cfg = json.loads(json.dumps(cur))
    # preview.14: what `[init]` sets with the user, without a terminal.
    # Each flag sets its whole key; "-" clears it.
    if "--language" in argv:
        set_or_drop(cfg, "language", opt("--language").strip().strip("-"))
    for k in FORBID_KEYS:
        flag = "--" + k.replace("_", "-")
        if flag in argv:
            set_or_drop(cfg, k, forbid_values(k, opt(flag)))
    if asks_allowed(argv):
        cfg, zone, tools = init_interview(cfg, zone, tools)
    elif "--yes" not in argv:
        print("(not a terminal: no questions asked -- the keys are in "
              "README, \".claude/cdd.json\")")
    if zone:
        cfg["timezone"] = zone
    else:
        cfg.pop("timezone", None)

    wrote = []
    if cfg != cur or not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        save(cfg_path, cfg)
        wrote.append(".claude/cdd.json" + (" (updated)" if cur else ""))
    else:
        print("kept .claude/cdd.json (unchanged)")
    for t in tools:
        if t == "claude":
            continue
        rel, spec = HOOK_WIRING[t]
        p = ROOT / rel
        if p.exists() and not force:
            why = wiring_problem(t)
            print(f"kept {rel} (exists" + (f"; {why} -- fix it or rerun "
                  f"with --force" if why else ", wired") + ")")
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        save(p, spec)
        wrote.append(rel)
    if any(t != "claude" for t in tools):
        a = ROOT / "AGENTS.md"
        if not a.exists():
            a.write_text("# Agent instructions\n\n" + AGENTS_POINTER)
            wrote.append("AGENTS.md")
        elif "CLAUDE.md" not in a.read_text():
            with a.open("a") as fh:
                fh.write("\n" + AGENTS_POINTER)
            wrote.append("AGENTS.md (appended)")
    # preview.14: the first `git add -A` of a new project took
    # events.jsonl and __pycache__ with it, because nothing wrote the
    # driver's lines before `pair start` or the first driver run
    # (journal/retro-20261210.md 9.5).
    if (ROOT / ".git").exists():
        gi = ROOT / ".gitignore"
        was = gi.read_text() if gi.exists() else None
        ensure_gitignore()
        if gi.read_text() != (was or ""):
            wrote.append(".gitignore" + (" (updated)" if was else ""))
    print(f"clock: {clock_label()}")
    if wrote:
        print("wrote " + ", ".join(wrote) + "\nCommit them: a loop runs in "
              "a worktree made from the branch, and reads them there.")
    failed = [f"cdd.json: {p}" for p in project_cfg_problems()]
    held = {k: cfg[k] for k in FORBID_KEYS if cfg.get(k)}
    broken, absent = forbid_tried() if held and not failed else ([], [])
    if held and not failed and not broken:
        print("tried on the hook, and held in every session of this "
              "project, this one included: "
              + json.dumps(held, ensure_ascii=False))
    for x in absent:
        print(f"  note: {x} names nothing here now -- check the spelling")

    print("checks (what `start` will check):")
    if forbid_read_gap():
        failed.append("hook: " + forbid_read_gap())
    failed += [f"hook: {x}" for x in broken]
    for p in failed:
        print(f"  {p}")
    for t in tools:
        if t == "claude":
            why = cli_problem() or hook_selftest("")
        else:
            why = backend_problem(t) or wiring_problem(t) \
                or hook_selftest(t)
        print(f"  {t}: " + (f"NOT READY -- {why}" if why else "ok"))
        if why:
            failed.append(t)
    unmetered = [b for b in BACKENDS if b not in METERED and (
        b in tools or b in model_backends(cfg.get("models")))]
    budgets = cfg.get("budgets")
    if unmetered and not (isinstance(budgets, dict)
                          and budgets.get("max_iterations")):
        print(f"  note: {'/'.join(unmetered)} report no cost -- a loop with "
              f"a role on them needs budgets.max_iterations, here or in "
              f"its Experiment.md")
    if failed:
        print("The files are written; `start` refuses until the NOT READY "
              "lines are fixed. Rerun `init` to check again.")
        sys.exit(1)


# ---------- start: worktree + a detached driver + go --------------------

def unfinished_here() -> bool:
    """A goal of this tree is already under way in its worktree (a resume
    needs no fresh review)."""
    target = ROOT.parent / f"{ROOT.name}-loop"
    return (target / "goal-state.json").exists()


def unfinished_other_goal(target: Path, cfg: dict) -> str:
    """The goal of an unfinished goal in `target` that is not `cfg`'s, or
    "". A signed-off goal leaves no goal-state.json, and the same goal
    with edited budgets has the same title, so neither is refused."""
    st = target / "goal-state.json"
    theirs = read_contract(target / "Goal.md")
    if not st.exists() or not isinstance(theirs, dict):
        return ""
    if slug(theirs) == slug(cfg):
        return ""
    return str(theirs.get("goal", "?"))


def seed_goal_files(src_root: Path, target: Path) -> None:
    """Copy the user-owned goal files into the worktree ONCE.

    Goal.md/goal.json are typically uncommitted, so a fresh worktree
    does not have them. Seed them; never overwrite.

    v8.1.9: this copied unconditionally on every `start`, resume
    included -- and the WORKTREE's goal.json is the one the running
    driver reads (rebind() + reload_budgets()). A user-approved budget
    raise made where the loop could see it was therefore reverted by the
    next restart, twice in one loop on 2026-08-02. It compounds: a
    restart itself costs an iteration (phase_iterate), so every repair
    round paid for the failure it was repairing -- three spurious
    `budget exhausted: max_iterations` escalations for a loop that had
    already done its work (journal/from-aibench-retro-20260802.md,
    problem 2b). Criteria stay frozen either way (loop-protocol.md #4);
    the only question here is which copy of a user-owned file wins, and
    it must be the one the loop is actually reading.
    """
    # preview.2, found by the T1' run: a Goal.md the worktree's branch
    # already carried (committed) won over the one the user had just
    # revised and reviewed, so a goal ran that nobody reviewed. On a FRESH
    # goal -- no goal-state.json in the worktree -- the user's copy wins;
    # the worktree's wins only on a resume, where its budgets may have
    # been raised.
    fresh = not (target / "goal-state.json").exists()
    # preview.9: Design.md too -- the user's, and often edited after the
    # last commit.
    for f in ("Goal.md", GOAL_REVIEW, "Design.md"):         # 8.4.0-preview
        src, dst = src_root / f, target / f
        if not src.exists():
            continue
        if not dst.exists() or (fresh and dst.read_text() != src.read_text()):
            dst.write_text(src.read_text())
        elif dst.read_text() != src.read_text():
            print(f"note: {dst} differs from {src} and WINS -- the loop "
                  f"reads the worktree's copy."
                  + (" Edit budgets there (they hot-reload: no restart, "
                     "no iteration spent)." if f == "Goal.md" else ""))
    # preview.12: steps the owner queued before `start` go with the goal.
    q = src_root / "next.jsonl"
    if fresh and q.is_file() and not (target / "next.jsonl").exists():
        shutil.move(str(q), str(target / "next.jsonl"))
        print("moved your queued next step(s) into the worktree")
    # v8.1.16: the gitignored parts of a working environment. A fresh
    # worktree has no `.env` and no virtualenv, so three consecutive
    # aibench loops failed their own preflight on the first `start` --
    # six of seven checks in one case -- and were repaired by hand
    # (journal/from-aibench-retro-20260902.md, problem 7). `.env` is
    # COPIED (secrets stay out of git either way); a venv is SYMLINKED,
    # because a worktree that reinstalled it would not be the
    # environment the goal was written against. Anything else a project
    # keeps outside git is still the preflight's to report.
    env = src_root / ".env"
    if env.is_file() and not (target / ".env").exists():
        (target / ".env").write_bytes(env.read_bytes())
        print("seeded .env into the worktree (copied, not committed)")
    for v in (".venv", "venv"):
        src, dst = src_root / v, target / v
        if src.is_dir() and not dst.exists():
            dst.symlink_to(src.resolve(), target_is_directory=True)
            print(f"linked {v} -> {src.resolve()}")


def phase_start(cfg: dict, allow_here: bool) -> None:
    """Create the loop's worktree, launch the driver detached, print
    where it went.

    v8.1.2. Starting a loop used to be six manual steps across two
    terminals -- create the worktree from a command the driver printed
    and then refused to run, cd, start tmux, remember the `| tee`, and
    keep a second shell around for `approve`. Every one of them was
    mechanical, and none of them needed a human.

    Deliberately SPAWNS rather than re-execs. `require_isolation()`
    refuses to relocate the process that owns every commit, and that
    judgement stands: this creates the worktree and starts a SEPARATE
    driver inside it.
    """
    # v8.1.2b: preflight BEFORE creating anything. `start` used to skip
    # it entirely (it is handled ahead of the gates in main()), so a
    # failing environment still got a worktree, a branch and a tmux
    # session, and printed "Loop started" for a driver that was already
    # dying inside tmux where nobody could see it. Observed on the first
    # real run: `check` said FAIL, `start` said started.
    preflight(cfg, resume=STATE.exists())

    if allow_here:
        target = ROOT
    else:
        if in_linked_worktree():
            target = ROOT                       # already in a worktree
        else:
            target = ROOT.parent / f"{ROOT.name}-loop"
            branch = f"loop/{slug(cfg)}"
            other = unfinished_other_goal(target, cfg)        # 8.3.3
            if other:
                die(f"{target} holds an unfinished loop for another goal:"
                    f"\n  '{other}'\n  This start would have resumed "
                    f"THAT loop under this goal's name. Finish it\n  "
                    f"(cd {target} && python3 .claude/driver/loop.py "
                    f"close), or remove that worktree, first.")
            if not target.exists():
                r = sh(f"git worktree add {shlex.quote(str(target))} "
                       f"-b {shlex.quote(branch)}")
                if r.returncode != 0:
                    die("Could not create the loop worktree:\n  "
                        + (r.stderr.strip() or r.stdout.strip()))
                event("worktree_created", detail=f"{target} on {branch}")
            seed_goal_files(ROOT, target)

    holder = driver_running(target)                       # 8.3.3
    if holder:
        die(f"A driver is already running in {target} ({holder}).\n"
            f"  status:  python3 .claude/driver/loop.py status")
    if not (target / ".claude" / "driver" / "loop.py").exists():
        die(f"{target} has no .claude/driver/loop.py -- the branch it "
            f"checked out predates the loop machinery. Commit .claude/ "
            f"first.")
    (target / "logs").mkdir(exist_ok=True)

    # preview.4 (T1, Mark: "拿掉tmux", 2026-12-04): the driver runs detached
    # in its own session, its output appended to logs/driver.log. tmux only
    # kept it alive past the terminal and told `start`/`status` whether it
    # ran; setsid does the first, the driver lock (8.3.3) the second, and
    # `loop.py stop` replaces killing the tmux session.
    log = target / "logs" / "driver.log"
    cmd = [sys.executable, ".claude/driver/loop.py"] \
        + (["--here"] if allow_here else [])
    with log.open("a") as out:
        proc = subprocess.Popen(
            cmd, cwd=str(target), stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(target)})

    # The driver runs its own gates in the worktree and dies loudly if
    # one fails. Wait, then report what really happened.
    time.sleep(3)
    if proc.poll() is not None:
        tail = "\n  ".join(log.read_text(errors="ignore").splitlines()[-12:]
                           ) if log.exists() else "(no driver.log)"
        die(f"The driver exited immediately. Its last output:\n\n  {tail}")

    gap = notify_gap()
    print(f"\nGoal started (driver pid {proc.pid}, detached).\n"
          f"  clock     {clock_label()}\n"
          f"  worktree  {target}\n"
          f"  log       {target}/logs/driver.log\n"
          f"  watch     tail -f {target}/logs/driver.log\n"
          f"  stop      python3 .claude/driver/loop.py stop   (`start` "
          f"resumes)\n"
          f"  status    python3 .claude/driver/loop.py status   (from here or "
          f"the worktree)\n"
          f"  nothing waits for you until the goal finishes (then read "
          f"journal/goal-*.md and sign off) or a confirmed redirect asks "
          f"you to change Goal.md\n"
          + (f"\n  !! {gap}\n" if gap else ""))


# ---------- status: for a human ----------------------------------------

# Events whose whole purpose is to make a human do something. These are
# never truncated in `status` (v8.1.4).
ACTIONABLE = ("escalate", "machine_stopped", "goal_finished",
              "experiment_done", "human_gate", "goal_redirect")


def goal_roles(gs: dict) -> dict:
    """Every session of the goal by role: its own (the Strategist, the
    close-outs, declarations, the conclusion) plus each experiment's
    (preview.7)."""
    out = {}
    for roles in [gs.get("roles") or {}] + [
            e.get("roles") or {} for e in gs.get("experiments", [])]:
        for k, r in roles.items():
            t = out.setdefault(k, {"sessions": 0, "minutes": 0.0, "usd": 0.0})
            for f in ("sessions", "minutes", "usd"):
                t[f] = round(t[f] + r.get(f, 0), 4)
            for m, n in (r.get("models") or {}).items():
                t.setdefault("models", {})[m] = t.get("models", {}).get(m, 0) + n
    return out


def role_table(cfg: dict, st: dict, live: bool = True) -> list:
    """Per-role model, effort, sessions, time and spend (v8.1.17), with
    the running session's elapsed time when `live`."""
    run = st.get("session_running") or {}
    # v8.1.18: 28-wide model column -- `claude-haiku-4-5-20251001low`
    # overflowed the 22 (JEVI; retro-20261015, C7).
    rows = ["roles             model                       effort  sessions  time     spend"]
    shown = list(ROLES) + [t for t in MODEL_TIERS
                     if t in cfg.get("models", {}) or t in st.get("roles", {})]
    # preview.8: the panel's sessions, which the rows left out (the 847
    # experiment toy's rows summed to $7.20 of $12.28)
    shown += [k for k in st.get("roles", {}) if k not in shown]
    for role in shown:
        base, _, tier = role.partition("_")
        _k, model, effort = session_choice(cfg, base, tier)
        t = st.get("roles", {}).get(role, {})
        if t.get("models"):              # preview.7: what ran, each model
            model = "+".join(t["models"])
        elif not live and role == "strategist" and not t.get("sessions"):
            # it runs between experiments, on the goal's state: an
            # experiment record showed it at 0 sessions (twaiOcrV2 retro)
            rows.append(f"  {role:<16}(runs per goal: see the goal record)")
            continue
        mins = t.get("minutes", 0.0)
        clock = f"{int(mins // 60)}h{int(mins % 60):02d}m" if mins >= 60 \
            else f"{mins:.0f}m"
        line = (f"  {role:<16}{model:<28}{effort:<8}{t.get('sessions', 0):<10}"
                f"{clock:<9}${t.get('usd', 0.0):.2f}")
        if live and run.get("role") == role:
            up = (time.time() - run.get("started_epoch", time.time())) / 60
            line += f"   <- running {up:.0f}m"
        rows.append(line)
    return rows


def _terminated(signum, frame):
    """SIGTERM (`loop.py stop`) leaves the way Ctrl-C does, so every
    cleanup runs: a running trial is killed with its group instead of
    outliving the driver (preview.4 live: without this, `stop` orphaned
    the trial -- it runs in its own session -- and a resume would have
    launched a second copy beside it)."""
    raise KeyboardInterrupt(f"signal {signum}")


def phase_stop() -> None:
    """`loop.py stop` (preview.4, T1): end this tree's driver and what it
    started in its session (a running session, a trial). State is saved
    as it goes, so `start` resumes where it stopped."""
    holder = driver_running(ROOT)
    m = re.match(r"pid (\d+)", holder)
    if not m:
        print("No driver is running here." + (f" ({holder})" if holder
                                              else ""))
        return
    pid = int(m.group(1))
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    # the driver kills a running trial first: SIGTERM, then its grace
    try:
        grace = kill_grace(experiment_cfg())
    except (SystemExit, Exception):
        grace = KILL_GRACE_SECONDS
    for _ in range(int(grace) + 60):
        if not driver_running(ROOT):
            break
        time.sleep(1)
    else:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    event("driver_stopped", detail=f"pid {pid}", by="user")
    print(f"stopped the driver (pid {pid}); `loop.py start` resumes.")


def phase_status(cfg: dict) -> None:
    """What is happening, in the order a human asks it.

    v8.1.2: this used to dump loop-state.json raw, which answers none of
    the four questions you actually have -- where is it, is it stuck, how
    much has it burned, does it need me?
    """
    gs = load(GSTATE, {}) or {}
    st = load(STATE, {})
    g = goal_cfg()
    if not gs and not st:
        print("No goal running in this tree. Nothing has run here yet.")
        return
    if gs:                                          # 8.4.0-preview
        gb = g.get("budgets") or {}
        if moves_line(g):                                   # preview.15
            print(f"number    {moves_line(g)}\n          {ruler_line()}")
        print(f"goal      {gs.get('goal', '?')}   phase {gs.get('phase')}")
        print(f"          ${gs.get('spent_usd', 0.0):.2f} of max_usd "
              f"{gb.get('max_usd', '-')} · {len(gs.get('experiments', []))} "
              f"of {gb.get('max_experiments', '-')} experiments · "
              f"{gs.get('gpu_hours', 0.0):.2f} GPU-h")
        for e in gs.get("experiments", []):
            print(f"          #{e['n']} {e['title'][:50]} -> {e['outcome']}"
                  f" ({unit_label(e)})"
                  + (" [yours]" if e.get("from_owner") else ""))
            for x in e.get("inspect") or []:                # preview.13
                print(f"             open first: {x['path']} -- "
                      f"{x['why'][:80]}")
        for r in queue_read():                              # preview.12
            print(f"          next (yours{queue_tag(r)}): {r['text'][:90]}")
        if gs.get("phase") == "awaiting_signoff":
            print(f">> WAITING FOR YOU: read {gs.get('packet')}, then "
                  f"loop.py signoff accept|caveats|reject \"<your words>\"")
        elif gs.get("phase") == "redirected":                # preview.7
            r = gs.get("redirect") or {}
            print(f">> WAITING FOR YOU: the direction needs you -- "
                  f"{r.get('question', '?')}\n   edit Goal.md here, "
                  f"loop.py review-goal, then loop.py start")
        elif not st:            # preview.4: between experiments, too
            held = driver_running(ROOT)
            print("driver    " + (f"running ({held})" if held else
                                  "not running -- stopped or died "
                                  "(start resumes)"))
        print()
    if not st:
        return
    b = cfg.get("budgets", {})
    # Two different clocks, and the difference is the whole point of
    # v8.1.7: `age` is how long ago you started this, `hours` is what
    # max_wall_hours actually meters.
    age = (time.time() - st.get("started_epoch", time.time())) / 3600
    alive = bool(driver_running(ROOT))                  # preview.4
    hours = wall_hours(st, live=alive)
    out = [f"framework {framework_label()}",           # v8.1.20
           f"experiment {cfg.get('goal', '(no Experiment.md here)')}",
           f"phase     {st.get('phase', '?')}"
           + (f"   ticket {st['current_ticket']}"
              if st.get("current_ticket") else ""),
           f"started   {st.get('started', '?')}  ({age:.1f}h ago)"]

    # "is it working, or is it dead" is the first question anyone asks,
    # and until v8.1.2c nothing answered it: a thinking phase and a
    # crashed driver rendered identically. (`alive` is computed above --
    # the metered runtime needs it too.)
    idle = ((time.time() - EVENTS.stat().st_mtime) / 60
            if EVENTS.exists() else None)
    out.append(
        "driver    "
        + (f"running ({driver_running(ROOT)})" if alive
           else "not running -- finished, stopped, or died (start resumes)")
        + (f"  ·  last event {idle:.0f}m ago" if idle is not None else ""))

    plan = ROOT / "Plan.md"
    if plan.exists():
        rows = [f"  [{'x' if d else ' '}] {i}  {t}"
                for i, t, _, d in tickets(plan.read_text())]
        if rows:
            done = sum(1 for r in rows if r.startswith("  [x]"))
            out += ["", f"tickets   {done}/{len(rows)} done"] + rows

    if cfg.get("criteria"):
        _, crit = check_criteria(cfg)
        out += ["", "criteria"] + [f"  {criteria_line(r)}" for r in crit]

    def cap(v, k, fmt="{:.0f}"):
        """`used / limit`, both in the same unit -- the unit lives in
        `fmt` so an absent limit renders as a bare "-"."""
        lim = b.get(k)
        return (fmt.format(v) + " / "
                + (fmt.format(lim) if lim is not None else "-"))
    out += ["", "budgets",
            f"  iterations  {cap(st.get('iteration', 0), 'max_iterations')}",
            f"  replans     {cap(st.get('replans', 0), 'max_replans')}",
            f"  spend       {cap(st.get('spent_usd', 0.0), 'max_usd', '${:.2f}')}",
            f"  runtime     {cap(hours, 'max_wall_hours', '{:.1f}h')}",
            f"  gpu         {cap(st.get('gpu_hours', 0.0), 'max_gpu_hours', '{:.1f}h')}"]

    out += [""] + role_table(cfg, st)

    if EVENTS.exists():
        recent = [json.loads(x) for x in
                  EVENTS.read_text().splitlines()[-8:] if x.strip()]
        out += ["", "recent"]
        for e in recent:
            head = f"  {e['ts'][11:19]}  {e['event']:<20} "
            d = str(e.get("detail", ""))
            # v8.1.4: the events that exist to make a human act print in
            # full. An escalate detail is the last 400 chars of the
            # session's stop report; truncating it to 54 gave the user a
            # window starting mid-word -- "generator stopped: t those
            # literal bac" -- for the one line that needed acting on
            # (journal/feedback-inbox.md 2026-07-30 item 5). Everything
            # else stays one scannable line.
            out.append(head + (textwrap.fill(
                d, width=96, subsequent_indent=" " * len(head))
                if e["event"] in ACTIONABLE else d[:54]))
    print("\n".join(out))


# ---------- main --------------------------------------------------------

# ---------- the goal: a chain of experiments (8.4.0-preview) -------------
#
# The human is at the front (Goal.md, written in discussion and frozen)
# and at the end (the final evaluation), nowhere in between. Between them
# the driver runs experiments one after another: a Strategist reads
# Concept, Goal and Findings and writes the next Experiment.md (or
# declares the goal reached / impossible), the inner loop runs it, a
# close-out Evaluator drafts what it taught, and the driver writes that
# into Findings.md. An agent may change HOW (which experiment, which
# plan); nothing changes WHAT counts as reached -- Goal.md is read-only
# to every session.

MAX_STRATEGIST_TRIES = 3
MAX_DECLARATIONS = 3


def load_gstate(g: dict) -> dict:
    gs = load(GSTATE, None)
    if isinstance(gs, dict) and gs.get("kind") == "goal":
        return gs
    gs = {"kind": "goal", "goal": str(g.get("goal", "")),
          "phase": "strategize", "started": now(),
          "started_epoch": time.time(), "run_hours": 0.0, "run_epoch": None,
          "experiments": [], "spent_usd": 0.0, "gpu_hours": 0.0,
          "declarations": [], "caps": {},
          "findings_at_start": FINDINGS.read_text()
          if FINDINGS.exists() else ""}
    save(GSTATE, gs)
    return gs


def goal_out_of_budget(g: dict, gs: dict) -> str:
    b = g.get("budgets") or {}
    if gs["spent_usd"] >= b.get("max_usd", 0):
        return (f"the goal's budget is spent: ${gs['spent_usd']:.2f} of "
                f"max_usd {b.get('max_usd')}")
    if is_number(b.get("max_gpu_hours")) \
            and gs["gpu_hours"] >= b["max_gpu_hours"]:
        return (f"the goal's GPU budget is spent: {gs['gpu_hours']:.2f} of "
                f"max_gpu_hours {b['max_gpu_hours']}")
    if is_number(b.get("max_wall_hours")) \
            and wall_hours(gs) >= b["max_wall_hours"]:      # preview.2
        return (f"the goal's runtime is spent: {wall_hours(gs):.1f} h of "
                f"max_wall_hours {b['max_wall_hours']}")
    if len(gs["experiments"]) >= b.get("max_experiments", 0):
        return (f"max_experiments {b.get('max_experiments')} run without "
                f"reaching the goal")
    return ""


def experiment_list(gs: dict) -> str:
    return "\n".join(
        f"  - experiment {e['n']}: {e['title']} -> {e['outcome']}"
        + (f" ({e['record']})" if e.get("record") else "")
        for e in gs["experiments"]) or "  (none yet)"


def strategist_prompt(g: dict, gs: dict, objection: str) -> str:
    b = g.get("budgets") or {}
    left_usd = b.get("max_usd", 0) - gs["spent_usd"]
    left_n = b.get("max_experiments", 0) - len(gs["experiments"])
    done = [e for e in gs["experiments"] if "spent_usd" in e]
    cost = (f"Experiments so far cost ${sum(e['spent_usd'] for e in done) / len(done):.2f} "
            f"each on average, most of it fixed (plan, review, audits, "
            f"close-out) whatever the runs cost. " if done else
            "Every experiment pays a fixed cost (plan, review, audits, "
            "close-out) whatever its runs cost. ")
    return (
        "Choose the next step toward the goal in Goal.md. Read Concept.md "
        "(the direction), Goal.md (what counts as reached, what counts as "
        "impossible, the budgets), Findings.md (what is known, ruled out "
        "and open), Architecture.md's Overview, and the records of the "
        f"experiments so far:\n{experiment_list(gs)}\n"
        f"Left for the whole goal: ${left_usd:.2f} and {left_n} "
        f"experiment(s). {cost}When runs are cheap, cover the whole range "
        f"in ONE experiment (preview.2: the T2 toy spent four experiments "
        f"on what one log-spaced sweep would have shown), and a "
        f"measurement on a proven harness takes `\"evaluation_cadence\": "
        f"\"final-pass\"`.\n\nWrite EITHER Experiment.md -- a `"
        f"{DIRECTION_HEADING}` section and a `## Contract` json block, per "
        "your instructions -- OR strategy.json {\"decision\": \"reached\" | "
        "\"impossible\", \"evidence\": \"...\"} when the evidence on disk "
        "says the goal is met, or cannot be met within what is left. "
        "Nothing else." + owner_lines(gs) + ruler_note() + rival_note(g, gs)
        + (f"\n\nYour last attempt was refused:\n{objection}"
           if objection else ""))


def phase_strategize(g: dict, gs: dict, last_word: bool = False) -> str:
    """'experiment', 'declared', or '' after MAX_STRATEGIST_TRIES refusals.
    A refusal goes back to the Strategist with the reason. `last_word`:
    no experiment is left, so only a declaration is taken, once."""
    objection = gs.pop("objection", "")
    step = None if last_word else next(iter(queue_read()), None)
    if step and step.get("kind") in OWNER_KINDS:            # preview.13
        STRATEGY.unlink(missing_ok=True)
        write_owner_unit(g, gs, step)
        queue_write([r for r in queue_read() if r != step])
        gs["owner_step"] = step["text"]
        return "experiment"
    for attempt in range(1, (1 if last_word else MAX_STRATEGIST_TRIES) + 1):
        for f in (EXPERIMENT, STRATEGY):
            f.unlink(missing_ok=True)
        claude(gs, "strategist", strategist_prompt(g, gs, objection)
               + (owner_step(step) if step else "")
               + ("\n\nNO experiment is left in the goal's budget. Write "
                  "ONLY strategy.json: declare what the evidence on disk "
                  "shows, or nothing if it shows neither." if last_word
                  else ""))
        if last_word and not STRATEGY.exists():
            EXPERIMENT.unlink(missing_ok=True)
            return ""
        if STRATEGY.exists() and step:                      # preview.12
            objection = ("The owner set the next step; a declaration waits "
                         "until it has run. Write Experiment.md for it.")
        elif STRATEGY.exists():
            d = load(STRATEGY, None)
            if isinstance(d, dict) and d.get("decision") in (
                    "reached", "impossible", "redirect") \
                    and str(d.get("evidence", "")).strip() \
                    and (d.get("decision") != "redirect"
                         or str(d.get("question", "")).strip()):
                return "declared"
            objection = ('strategy.json must be {"decision": "reached" | '
                         '"impossible", "evidence": "<what on disk shows '
                         'it>"}, or {"decision": "redirect", "evidence": '
                         '"...", "question": "<what only the user can '
                         'decide>"}')
        elif EXPERIMENT.exists():
            objection = contract_error(EXPERIMENT)
            if not objection:
                cfg = experiment_cfg()
                problems = contract_problems(cfg) + experiment_problems(
                    EXPERIMENT.read_text(), cfg, findings_read())
                taken = sorted({c["source"] for c in cfg.get("criteria", [])
                                if isinstance(c, dict)
                                and isinstance(c.get("source"), str)
                                and (ROOT / c["source"]).exists()})
                if taken:
                    problems.append(
                        "criteria sources already exist (an earlier "
                        "experiment's evidence): " + ", ".join(taken)
                        + " -- name paths only this experiment writes")
                if not problems:
                    if step:        # taken: it leaves the queue
                        queue_write([r for r in queue_read()
                                     if r != step])
                        gs["owner_step"] = step["text"]
                    return "experiment"
                objection = ("Experiment.md is not usable:\n  - "
                             + "\n  - ".join(problems))
        else:
            objection = "You wrote neither Experiment.md nor strategy.json."
        event("strategist_refused",
              detail=f"attempt {attempt}: {' '.join(objection.split())[:300]}")
    gs["objection"] = objection
    save(GSTATE, gs)
    return ""


def phase_declaration(g: dict, gs: dict) -> bool:
    """A declared 'reached' or 'impossible' stands only if an independent
    Evaluator confirms it (A6, D4): giving up early is self-grading too."""
    d = load(STRATEGY, {}) or {}
    if d.get("decision") == "redirect":                     # preview.7
        ask = (f"The Strategist asks to stop the goal for the user: "
               f"{str(d.get('question', ''))[:600]}")
        rule = ("CONFIRM only if the evidence on disk shows that going on "
                "under Goal.md as written leads where the user would not "
                "want -- a premise it rests on refuted, its judging rule "
                "unusable on what was found -- and that no experiment, "
                "Findings entry or line of Goal.md can settle it. REJECT a "
                "question the loop can answer itself, saying how.")
    else:
        ask = (f"The Strategist declares the goal "
               f"{str(d.get('decision')).upper()}.")
        rule = ("CONFIRM only if the evidence on disk carries the "
                "declaration -- for 'impossible', that no experiment "
                "within what is left could plausibly reach the goal. "
                "REJECT otherwise, saying what an experiment would have "
                "to show.")
    evaluator_verdict(
        gs, f"Mode 5 -- declaration review. {ask} Read Goal.md, "
            f"Concept.md, Findings.md, strategy.json and the experiment "
            f"records:\n{experiment_list(gs)}\n{rule} Write Evaluation.md "
            f'and verdict.json {{"verdict": "CONFIRM" | "REJECT", '
            f'"reason": "..."}}.',
        point="declaration")
    v = load(VERDICT, {}) or {}
    ok = v.get("verdict") == "CONFIRM"
    reason = str(v.get("reason", "no usable verdict.json"))
    gs["declarations"].append({
        "decision": d.get("decision"), "confirmed": ok, "at": now(),
        "evidence": str(d.get("evidence", ""))[:2000],
        "reason": reason[:2000]})
    STRATEGY.unlink(missing_ok=True)
    for f in ("Evaluation.md", "verdict.json"):
        (ROOT / f).unlink(missing_ok=True)
    event("declaration_" + ("confirmed" if ok else "rejected"),
          detail=f"{d.get('decision')}: {' '.join(reason.split())[:300]}")
    if not ok:
        gs["objection"] = (f"Your declaration '{d.get('decision')}' was "
                           f"REJECTED by the Evaluator: {reason}\nPropose "
                           f"an experiment that addresses it.")
    save(GSTATE, gs)
    return ok


def unit_label(exp: dict) -> str:
    """`answers U3`, or what the owner's unit is, for a line of status."""
    if exp.get("kind") in OWNER_KINDS:
        return f"your {exp['kind']}"
    return f"answers {exp.get('answers')}" + (
        ", set by you" if exp.get("from_owner") else "")


def begin_experiment(g: dict, gs: dict) -> dict:
    """Freeze the contract the review passed: register a new unknown,
    clamp the budgets to what the goal has left (D6), record why."""
    cfg = experiment_cfg()
    n = len(gs["experiments"]) + 1
    ans = cfg.get("answers")
    if ans == "new":
        f = findings_read()
        ans = findings_add(f, "open", cfg.get("question", ""),
                           f"experiment {n}") or "?"
        findings_write(f)
    b = g.get("budgets") or {}
    caps = {"max_usd": round(b.get("max_usd", 0) - gs["spent_usd"], 2)}
    if is_number(b.get("max_gpu_hours")):
        caps["max_gpu_hours"] = round(b["max_gpu_hours"] - gs["gpu_hours"], 3)
    # preview.3, found by the toy's panel goal review: Goal.md's
    # max_iterations -- which `check` asks for when a role runs on an
    # unmetered CLI -- was read nowhere. It caps every experiment.
    if is_number(b.get("max_iterations")):
        caps["max_iterations"] = b["max_iterations"]
    gs["caps"] = caps
    m = re.search(r"^" + re.escape(DIRECTION_HEADING)
                  + r"[ \t]*\n(.*?)(?=^## |\Z)",
                  EXPERIMENT.read_text(), re.M | re.S)
    why = " ".join((m.group(1) if m else "").split())
    why = clip(why, 400)
    exp = {"n": n, "title": str(cfg.get("goal", f"experiment {n}")),
           "answers": ans, "why": why, "outcome": "running",
           "started": now(), "kind": unit_kind(cfg)}
    if gs.get("owner_step"):                                # preview.12
        exp["from_owner"] = gs.pop("owner_step")
    gs["experiments"].append(exp)
    gs["phase"] = "experiment"
    save(GSTATE, gs)
    event("experiment_start",
          detail=f"experiment {n}: {exp['title']} ({unit_label(exp)})")
    if exp.get("from_owner"):
        event("owner_step", by="user",
              detail=f"experiment {n} is the owner's next step: "
                     f"{exp['from_owner'][:300]}")
    return exp


def run_inner() -> dict:
    """One experiment through the inner loop (plan, contract review,
    gate, tickets, final audit). An escalation, a refused gate or a die()
    inside it ENDS the experiment instead of the driver; classify() reads
    what happened from the events."""
    cfg = experiment_cfg()
    st = None
    try:
        preflight(cfg, resume=STATE.exists())
        if not STATE.exists():
            evidence_gate(cfg)
        fresh = not STATE.exists()
        st = load_state()
        if fresh:               # preview.13: what the closing audit diffs
            st["base"] = sh("git rev-parse HEAD").stdout.strip()
        criteria_at_resume(cfg, st)
        clock_start(st)
        event("loop_start" if st["iteration"] == 0 else "loop_resume",
              detail=cfg.get("goal", ""))
        try:
            if st["phase"] == "plan":
                phase_plan(cfg, st)
            if st["phase"] == "contract_review":
                review_plan(cfg, st)
            if st["phase"] == "gate":
                if human_gate_holds(st):                    # preview.2
                    return st
                auto_gate(st, "plan")
                gate_cleared(cfg, st, "plan approved")
                st["phase"] = "iterate"
                save(STATE, st)
            if st["phase"] == "iterate":
                phase_iterate(cfg, st)
            if st["phase"] == "final_eval":
                phase_final(cfg, st)
        finally:
            clock_stop(st)
            try:
                rec = write_journal(cfg, st)
                event("journal_written", detail=str(rec.relative_to(ROOT)))
            except Exception as exc:                   # never mask
                print(f"(journal record failed: {exc})", file=sys.stderr)
    except SystemExit:
        pass
    if st is None:                  # died before it had a state: record it
        st = load_state() if not STATE.exists() else (load(STATE, {}) or {})
        try:
            write_journal(cfg, st)
        except Exception:
            pass
    return st


def classify(st: dict, ev_from: int) -> tuple:
    """(outcome, reason) of an experiment, from what THIS run emitted (D9).

    done      its criteria read green and the final audit passed
    answered  a pre-registered outcome happened (escalation kind result)
    machine   the machine cannot continue: alert, stop, `start` resumes
    paused    the user's pause-after
    ended     anything else: a defect, a budget, a refused gate
    """
    evs = []
    try:
        for line in EVENTS.read_text().splitlines()[ev_from:]:
            try:
                evs.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    kinds = [e.get("event") for e in evs]
    if st.get("awaiting_human"):                            # preview.2
        return "human", "the first plan waits for the user"
    if st.get("phase") == "done":
        r = next((e for e in reversed(evs) if e.get("event")
                  == "experiment_passed"), {})
        return "done", str(r.get("detail", "criteria met, final audit PASS"))
    if kinds and kinds[-1] == "paused":
        return "paused", str(evs[-1].get("detail", ""))
    esc = next((e for e in reversed(evs) if e.get("event") == "escalate"),
               None)
    if "network_wait_exhausted" in kinds or (
            esc and esc.get("escalation") == "infrastructure"):
        why = next((e.get("detail") for e in reversed(evs) if e.get("event")
                    in ("network_wait_exhausted", "escalate")), "")
        return "machine", str(why)
    if esc and esc.get("escalation") == "result":
        return "answered", str(esc.get("detail", ""))
    if esc:
        return "ended", str(esc.get("detail", ""))
    if LAST_DIE[0]:
        return "ended", " ".join(LAST_DIE[0].split())
    return "ended", "the experiment stopped without a recorded reason"


INSPECT_MAX = 5


def closeout_ask(exp: dict) -> str:
    """The verdict a close-out writes: a question says what happened to
    its unknown; the owner's change or run has none (preview.13), and a
    run names what the owner should open first."""
    shape = ('{"verdict": "CLOSED", "summary": "<one line>", "findings": '
             '{"add": [{"section": "known"|"ruled_out"|"open", "text": '
             '"..."}], "supersede": [{"id": "...", "why": "..."}]')
    kind = exp.get("kind")
    if kind not in OWNER_KINDS:
        return (f"You MUST say what happened to {exp['answers']}, the "
                f"unknown it was run to answer. Write Evaluation.md and "
                f"verdict.json " + shape + f', "answer": {{"id": '
                f'"{exp["answers"]}", "status": "answered"|"partial"|'
                f'"unanswered", "how": "..."}}}}}}.')
    ask = (f"It was the owner's {kind}, not a question: there is no "
           f"unknown to answer and no outcome was pre-registered. File "
           f"what it showed as facts, each with its file and number; an "
           f"Open entry only for what the owner must decide next. ")
    if kind == "run":
        return (ask + f"Then name up to {INSPECT_MAX} outputs the owner "
                "should open FIRST -- the ones most likely wrong (a "
                "failure, the lowest agreement, the nearest a threshold), "
                "not the best -- each with why. Write Evaluation.md and "
                "verdict.json " + shape + '}, "inspect": [{"path": '
                '"<an output on disk>", "why": "<what to look for>"}]}.')
    return ask + "Write Evaluation.md and verdict.json " + shape + "}}."


def inspect_list(items) -> list:
    """The outputs a run's close-out named, kept when they are on disk."""
    out = []
    for x in items if isinstance(items, list) else []:
        path = str(x.get("path", "")).strip() if isinstance(x, dict) else ""
        src = inside_project(path) if path else None
        if src is not None and src.exists():
            out.append({"path": path, "why": " ".join(
                str(x.get("why", "")).split())[:200]})
    return out[:INSPECT_MAX]


def close_out(g: dict, gs: dict, outcome: str, reason: str,
              st: dict) -> None:
    """End one experiment (D5, A2, A8): keep its record and its own spec,
    let a close-out Evaluator draft what it taught, write that into
    Findings.md, clear the ephemerals, commit, and send the digest."""
    exp = gs["experiments"][-1]
    cfg = experiment_cfg()
    rec = journal_path(cfg, st)
    record = rec.stem
    raw = ROOT / "journal" / "raw" / record
    keep_raw(raw, EXPERIMENT_RAW)
    # preview.8: what the audits filed goes in FIRST, so the close-out
    # reads it and does not draft it again -- drafted after, the 847
    # experiment toy's Findings held K2 = K7, U2 = U5, U3 ~ U7.
    f = findings_read()
    routed = [fid for section, line in open_findings(st)   # A2; by kind
              if (fid := findings_add(f, section, line, record))]
    findings_write(f)
    filed = (f"\nFindings.md already holds what this experiment's audits "
             f"filed: {', '.join(routed)}. Do not add these again; "
             f"supersede one only if your entry replaces it."
             if routed else "")
    evaluator_verdict(
        gs, f"Mode 4 -- close-out of experiment {exp['n']} "
            f"({exp['title']}). It ended: {outcome} -- {reason[:800]}\n"
            f"Read {raw.relative_to(ROOT)}/ (its Experiment.md, Plan.md, "
            f"Evaluation.md, ledger.jsonl, events.jsonl), the record "
            f"{rec.relative_to(ROOT)} and Findings.md. Draft what this "
            f"experiment taught, and nothing it did not show. "
            + closeout_ask(exp) + filed + design_prompt()
            + (f"\nThe driver scored its output with the project's ruler: "
               f"{json.dumps(st['score']['nums']) or st['score']['why']}; "
               f"the scoreboard before it: {ruler_line()}. Say in the "
               f"summary how it compares." if st.get("score") else ""))
    v = load(VERDICT, {}) or {}
    applied = [f"+{fid}" for fid in routed] \
        + apply_findings(v.get("findings"), record)
    built = apply_design(v.get("design"), record)           # preview.9
    keep_raw(raw, ["Evaluation.md"], {"Evaluation.md": "closeout.md"})
    n_words = words(FINDINGS.read_text()) if FINDINGS.exists() else 0
    if n_words > FINDINGS_WARN_WORDS:                       # preview.2
        event("core_doc_oversize",
              detail=f"Findings.md is {n_words:,} words (warn at "
                     f"{FINDINGS_WARN_WORDS:,}): the next close-outs should "
                     f"supersede what later experiments made redundant")
    gs["spent_usd"] = round(gs["spent_usd"] + st.get("spent_usd", 0.0), 4)
    gs["gpu_hours"] = round(gs["gpu_hours"] + st.get("gpu_hours", 0.0), 3)
    summary = " ".join(str(v.get("summary", "")).split())[:300]
    exp.update({"outcome": outcome, "reason": " ".join(reason.split())[:500],
                "record": str(rec.relative_to(ROOT)), "summary": summary,
                "findings": applied, "ended": now(),
                "spent_usd": round(st.get("spent_usd", 0.0), 4),
                "gpu_hours": round(st.get("gpu_hours", 0.0), 3),
                "roles": st.get("roles", {}),               # preview.7
                "design_built": built})
    scored = book_score(st, exp, record)                    # preview.16
    if exp.get("kind") == "run":                            # preview.13
        exp["inspect"] = inspect_list(v.get("inspect"))
    # preview.2: the copy made at the top missed the close-out's own
    # events (its Evaluator session, a Findings warning); refresh it.
    keep_raw(raw, ["events.jsonl"])
    removed = remove_ephemeral()
    gs["phase"], gs["caps"] = "strategize", {}
    save(GSTATE, gs)
    sha = git_commit(
        f"exp(loop): experiment {exp['n']} {exp['title']} -- {outcome}\n\n"
        f"{summary}\nreason: {exp['reason']}\n"
        + (f"score: {scored}\n" if scored else "") +
        f"{unit_label(exp)}; Findings: {', '.join(applied) or 'unchanged'}\n"
        + (f"Design rows built: {', '.join(built)}\n" if built else "") +
        f"record: {exp['record']}; spec and machine records in "
        f"{raw.relative_to(ROOT)}/\nremoved: {', '.join(removed) or 'none'}")
    # preview.9: after the commit, so what the example leaves behind is
    # never in this experiment's record; before the digest, which names
    # the page.
    gs["example"] = write_views(g, gs)
    save(GSTATE, gs)
    b = g.get("budgets") or {}
    event("experiment_done",
          detail=f"experiment {exp['n']} ({exp['title']}): {outcome} -- "
                 f"{summary or exp['reason'][:200]}"
                 + (f" | {scored[:160]}" if scored else "") + " | Findings "
                 f"{', '.join(applied) or 'unchanged'} | goal spend "
                 f"${gs['spent_usd']:.2f} of {b.get('max_usd')} | "
                 f"{len(gs['experiments'])} of {b.get('max_experiments')} "
                 f"experiments | see {ROOT / STATUS_VIEW}"
                 + ("" if gs["example"]["status"] == "ok" else
                    f" (example {gs['example']['status']})")
                 + (" | open first: " + ", ".join(
                     x["path"] for x in exp["inspect"])
                    if exp.get("inspect") else ""),
          outcome=outcome, commit=sha)


def findings_diff(before: str) -> tuple:
    """(entries new since `before`, entries moved to History since)."""
    def parse(text):
        d, sec = {}, None
        titles = {t.lower(): k for k, t, _ in FINDINGS_SECTIONS}
        for line in text.splitlines():
            h = re.match(r"^## (.+?)\s*$", line)
            if h:
                sec = titles.get(h.group(1).lower())
                continue
            m = FINDING.match(line)
            if sec and m:
                d[m.group(1)] = (sec, m.group(2))
        return d
    old = parse(before)
    new = parse(FINDINGS.read_text()) if FINDINGS.exists() else {}
    added = [(i, sec, t) for i, (sec, t) in new.items() if i not in old]
    moved = [(i, t) for i, (sec, t) in new.items()
             if sec == "history" and old.get(i, ("", ""))[0] != "history"
             and i in old]
    return added, moved


PACKET_ENTRIES = 8
# preview.16 (journal/retro-20261217-twaiocrv2.md, problem 6): five
# sign-offs asked the owner 41 questions, 27 of them counting rules and
# disclosures; the answers were "as you suggest". A question is one whose
# answer changes what happens next.
DECISIONS_MAX = 3
DECISION_LABEL = {"reached": "reached",
                  "impossible": "impossible (confirmed by an Evaluator)",
                  "unreached": "not reached within the budget — not a "
                               "finding that it cannot be"}


def refusals(since: str) -> str:
    """What the hook refused since then, counted by the driver, so no
    experiment has to (preview.16): two redirects and four replans of one
    project were about how to count refused calls."""
    by, forbidden = {}, 0
    for ln in denial_records():
        ts, role = (ln.split("\t") + [""])[:2]
        if ts >= since:
            by[role] = by.get(role, 0) + 1
            forbidden += "\tnet=forbid " in ln
    if not by:
        return "the hook refused nothing while this goal ran"
    return (f"the hook refused {sum(by.values())} call(s) while this goal "
            f"ran ({', '.join(f'{r} {n}' for r, n in sorted(by.items()))}), "
            f"{forbidden} of them on what you forbade; none went through "
            f"(logs/denials.log)")


def write_goal_packet(g: dict, gs: dict, v: dict) -> Path:
    """The final evaluation, one page (A7): the answer and its audit, what
    Findings learned, what to inspect within the human-effort budget, the
    chain of experiments and why each, spend and time. The sign-off at the
    bottom replaces the delegated Feedback block."""
    stamp = re.sub(r"[^0-9]", "", gs["started"])[:14]
    path = ROOT / "journal" / f"goal-{stamp[:8]}-{stamp[8:14]}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    added, moved = findings_diff(gs.get("findings_at_start", ""))
    b = g.get("budgets") or {}
    cal = (time.time() - gs.get("started_epoch", time.time())) / 3600
    out = [f"# Goal — {g.get('goal', '?')}", "",
           f"_Final evaluation, written by the driver {now()}. Read it, "
           f"inspect the samples, then sign off at the bottom:_ "
           f"`python3 .claude/driver/loop.py signoff accept|caveats|reject "
           f'"<your words>"`', ""]
    if moves_line(g):                                       # preview.15
        out += ["## What it moved", f"- {moves_line(g)}",
                f"- the ruler: {ruler_line()}"]
        out += [f"- experiment {e['n']}: {e['score']}"      # preview.16
                for e in gs["experiments"] if e.get("score")] + [""]
    out += ["## Answer",
           f"- Decision: **{DECISION_LABEL.get(gs.get('decision'), gs.get('decision'))}** — "
           f"{' '.join(str(gs.get('decision_reason', '')).split())[:600]}",
           f"- Answer: {v.get('answer', '(the goal-level audit wrote none)')}",
           f"- Conclusion audit (Evaluator): "
           f"{v.get('conclusion_audit', '(none)')}"]
    if v.get("panel_note"):                 # preview.8 (847 experiment toy)
        out.append(f"- **One evaluator audited this conclusion**: "
                   f"{v['panel_note']}")
    out += ["", "## What Findings learned during this goal"]
    # preview.2: counts, then what bears on the answer, each one line;
    # the T2 packet listed all 22 entries in full (2,092 words).
    by = {}
    for _, sec, _t in added:
        by[sec] = by.get(sec, 0) + 1
    out.append("- " + (" · ".join(f"{dict((k, t) for k, t, _ in FINDINGS_SECTIONS)[k]} +{n}"
                                   for k, n in by.items()) or "nothing new")
               + (f" · {len(moved)} moved to History" if moved else "")
               + " — the full list is in Findings.md")

    def short(t):
        t = t.split(" — source:")[0]
        return clip(t, 200)
    key = [(i, sec, t) for i, sec, t in added
           if sec in ("known", "ruled_out")][:PACKET_ENTRIES]
    out += [f"- {i}: {short(t)}" for i, _sec, t in key]
    rest = len([a for a in added if a[1] in ("known", "ruled_out")]) - len(key)
    if rest > 0:
        out.append(f"- … and {rest} more Known / Ruled out in Findings.md")
    out += ["", f"## For you to inspect (human-effort budget: "
                f"{g.get('human_effort', 'not stated in Goal.md')})"]
    samples = v.get("samples") if isinstance(v.get("samples"), list) else []
    out += [f"- `{x.get('path')}` — {x.get('why', '')}" for x in samples
            if isinstance(x, dict)] or ["- (the audit chose none)"]
    dec, told = [[" ".join(str(x).split()) for x in v.get(k) or []
                  if str(x).strip()] for k in ("decisions", "disclosed")]
    if dec:                    # preview.7 (twaiOcrV2 retro, problem 8)
        out += ["", "## Decisions only you can make (answer each by its "
                    "number in your sign-off)"]
        out += [f"- S{i}: {x}" for i, x in
                enumerate(dec[:DECISIONS_MAX], 1)]
    told = dec[DECISIONS_MAX:] + told                       # preview.16
    out += ["", "## Disclosed (nothing to answer)"] + [
        f"- {x}" for x in told] + [f"- {refusals(gs.get('started', ''))}"]
    out += ["", "## The chain of experiments", "",
            "| # | experiment | answers | outcome | what it showed | spend |",
            "|---|---|---|---|---|---|"]
    out += [f"| {e['n']} | {e['title']} | {unit_label(e).replace('answers ', '')} | {e['outcome']} | "
            f"{(e.get('summary') or e.get('reason', '')).replace('|', '/')[:200]} | "
            f"${e.get('spent_usd', 0.0):.2f} |" for e in gs["experiments"]]
    out += [""] + [f"- why #{e['n']}: "
                   + clip(e.get("why", ""), 240)
                   for e in gs["experiments"]]
    if gs["declarations"]:
        out += ["", "Declarations:"] + [
            f"- {d['at']} {d['decision']} — "
            f"{'confirmed' if d['confirmed'] else 'rejected'}: "
            f"{' '.join(d['reason'].split())[:300]}"
            for d in gs["declarations"]]
    gr = load(ROOT / GOAL_REVIEW, {}) or {}
    acc = [it for it in gr.get("items") or [] if it.get("status") == "accepted"]
    if acc or gr.get("accepted"):                           # preview.4
        out += ["", f"The goal review (round {gr.get('round', 1)}) left "
                    "standing, by your decision:"] + [
            f"- {it['id']} [{it['check']}] {it['claim'][:200]} -- you: "
            f"{it['why']}" for it in acc] + (
            [f"- the whole review -- you: {gr['accepted']}"]
            if gr.get("accepted") else [])
    splits = [r for r in (json.loads(l) for l in (ROOT / PANEL_LOG)
                          .read_text().splitlines() if l.strip())
              if r.get("ts", "") >= gs.get("started", "") and r.get("split")] \
        if (ROOT / PANEL_LOG).exists() else []
    if splits:                                              # preview.3
        out += ["", "Where the panel of evaluators disagreed (the reasons "
                    "are in each record's Evaluation):"] + [
            f"- {r['ts']} {r['point']}: " + ", ".join(
                f"{k} {w}" for k, w in r["members"].items())
            + f" -> {r['combined']}" for r in splits[-8:]]
    out += ["", "## Spend and time",
            f"- ${gs['spent_usd']:.2f} of max_usd {b.get('max_usd')} · "
            f"{gs['gpu_hours']:.2f} GPU-h"
            + (f" of {b['max_gpu_hours']}" if 'max_gpu_hours' in b else "")
            + f" · {len(gs['experiments'])} of {b.get('max_experiments')} "
              f"experiments · {cal:.1f} h on the calendar", "",
            "```"] + role_table(experiment_cfg(), {"roles": goal_roles(gs)},
                                 live=False) + ["```", "",
            "## Sign-off (yours)",
            "- Verdict: [accept | caveats | reject]",
            "- Your words:", ""]
    path.write_text("\n".join(out))
    return path


# preview.8: the final evaluation (Mode 7, Mode 6) may run past max_usd
# by this share of it. The chain spends to the cap; the 847 experiment
# toy's declaration left $0.02, a conclusion member died on the cap in
# 5 s and one member decided. The final evaluation is the one audit the
# user reads; it is bought. A list, not a state field: a crash must not
# leave a later session holding the reserve.
FINAL_RESERVE = 0.1
_FINAL_RESERVE = [0.0]
# preview.16: an experiment's own cap is the Strategist's guess. One with
# every ticket done and its bar met died in its final audit on a $3 cap,
# $0.15 in, with $4.7 of the goal's unspent, and was closed as a failure.
# The audit that closes an experiment spends what the GOAL has left.
_CLOSING = [False]


@contextlib.contextmanager
def closing_audit():
    _CLOSING[0] = True
    try:
        yield
    finally:
        _CLOSING[0] = False


@contextlib.contextmanager
def final_evaluation():
    _FINAL_RESERVE[0] = FINAL_RESERVE
    try:
        yield
    finally:
        _FINAL_RESERVE[0] = 0.0


def one_system(g: dict, gs: dict) -> str:
    """Asked when `reached` read its numbers from more than one
    experiment: each is the newest of its kind, not of one system."""
    used = {c["experiment"]: c["source"] for c in goal_criteria(g, gs)
            if isinstance(c, dict) and c.get("experiment")}
    return (f"The reached numbers come from experiments "
            + ", ".join(f"{n} ({s})" for n, s in sorted(used.items()))
            + ": say whether they describe ONE system. "
            if len(used) > 1 else "")


def finish_goal(g: dict, gs: dict, decision: str, reason: str) -> None:
    """Reached or impossible: the goal-level audit, the packet, the push.
    Then the driver stops; the human's sign-off closes the goal."""
    gs["decision"], gs["decision_reason"] = decision, reason
    gs["phase"] = "finishing"
    save(GSTATE, gs)
    stamp = re.sub(r"[^0-9]", "", gs["started"])[:14]
    raw = ROOT / "journal" / "raw" / f"goal-{stamp[:8]}-{stamp[8:14]}"
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "Findings-at-start.md").write_text(
        gs.get("findings_at_start") or "(no Findings.md when the goal began)\n")
    with final_evaluation():
        evaluator_verdict(
            gs, f"Mode 6 -- the goal is finished: {decision} ({reason[:600]}). "
                f"Read Goal.md (including its human-effort budget), Concept.md, "
                f"Findings.md, {raw.relative_to(ROOT)}/Findings-at-start.md and "
                f"the experiment records:\n{experiment_list(gs)}\n"
                f"Audit the CONCLUSION, not the tickets: does the evidence carry "
                f"it, or does it say more than was shown (scope, effect size, "
                f"caveats)? {one_system(g, gs)}"
                f"Then choose what the human should inspect, within "
                f"the human-effort budget, most informative first. "
                f"List under `decisions` at most {DECISIONS_MAX} questions "
                f"only the user can settle and whose answer changes what "
                f"happens NEXT, each with what you recommend. A caveat, a "
                f"counting rule, a departure already weighed or an Open entry "
                f"that waits is not one: it goes under `disclosed`, one line "
                f"each, and asks for nothing. Write "
                f'Evaluation.md and verdict.json {{"verdict": "REPORTED", '
                f'"answer": "...", "conclusion_audit": "...", "samples": '
                f'[{{"path": "...", "why": "..."}}], "decisions": ["..."], '
                f'"disclosed": ["..."]}}.',
            point="conclusion")
    v = load(VERDICT, {}) or {}
    packet = write_goal_packet(g, gs, v)
    keep_raw(raw, ["Evaluation.md"], {"Evaluation.md": "goal-evaluation.md"})
    for f in ("Evaluation.md", "verdict.json"):
        (ROOT / f).unlink(missing_ok=True)
    sh(f"git add -f -- {shlex.quote(str((raw / 'Findings-at-start.md').relative_to(ROOT)))}")
    gs["phase"], gs["packet"] = "awaiting_signoff", str(packet.relative_to(ROOT))
    save(GSTATE, gs)
    git_commit(f"goal(loop): {decision} -- {g.get('goal', '')}\n\n"
               f"{reason[:1000]}\nfinal evaluation: {gs['packet']}")
    write_views(g, gs, run=False)                           # preview.9
    event("goal_finished",
          detail=f"{decision}: {' '.join(reason.split())[:200]} -- read "
                 f"{gs['packet']}, then sign off: loop.py signoff "
                 f'accept|caveats|reject "<your words>"', decision=decision)


def machine_stop(gs: dict, why: str) -> None:
    """The one exception to 'only at the end' (A6): nothing an agent can
    fix -- a dead host, a lapsed login, a full disk, an outage past its
    wait. Alert, stop; `start` resumes where it stopped."""
    save(GSTATE, gs)
    event("machine_stopped",
          detail=f"{' '.join(why.split())[:400]} -- fix it, then `python3 "
                 f".claude/driver/loop.py start` resumes the goal")
    sys.exit(1)


def declared_end(g: dict, gs: dict, d: dict) -> bool:
    """A confirmed declaration: a redirect stops for the user; 'reached'
    first passes the human step; then the goal finishes. False when
    the goal goes on (preview.7)."""
    if d.get("decision") == "redirect":
        goal_redirect(gs, d)
        return True
    if d.get("decision") == "reached" and human_step_problem(g, gs):
        return False
    finish_goal(g, gs, str(d.get("decision")), str(d.get("evidence", "")))
    return True


def goal_redirect(gs: dict, d: dict) -> None:
    """The third time a person is asked (preview.7; Mark, 2026-12-07:
    "人還是在ask跟final evaluation才涉入判斷或者中途發現方向不正確，要
    調整"). Confirmed like any declaration, so the Strategist cannot use
    it for a question the loop can answer; the goal stops until the user
    changes Goal.md, has it reviewed, and starts it again."""
    q = " ".join(str(d.get("question", "")).split())
    gs["phase"] = "redirected"
    gs["redirect"] = {"question": q[:1000], "at": now(),
                      "evidence": str(d.get("evidence", ""))[:2000],
                      "goal_hash": goal_hash()}
    save(GSTATE, gs)
    event("goal_redirect",
          detail=f"the direction needs you: {q[:300]} -- edit Goal.md in "
                 f"{ROOT}, `loop.py review-goal`, then `loop.py start`")


def redirect_problem(gs: dict) -> str:
    """Why a redirected goal may not resume yet, or ""."""
    if (gs.get("redirect") or {}).get("goal_hash") == goal_hash():
        return ("the goal is waiting for you: change Goal.md for the "
                "redirect (" + str(gs["redirect"].get("question", ""))[:300]
                + "), then review-goal, then start")
    return goal_review_problem()


def resume_redirect(g: dict, gs: dict) -> bool:
    """Resume after the user changed Goal.md; False if they have not."""
    why = redirect_problem(gs)
    if why:
        print(why)
        return False
    r = gs.pop("redirect")
    gs.setdefault("redirects", []).append({**r, "resumed": now()})
    gs["goal"], gs["phase"] = str(g.get("goal", "")), "strategize"
    gs["objection"] = (f"The user changed Goal.md after your redirect "
                       f"({r['question'][:400]}). Re-read it before you "
                       f"choose.")
    f = findings_read()
    findings_add(f, "known", f"The user redirected the goal: "
                             f"{r['question'][:300]}; Goal.md changed",
                 "redirect")
    findings_write(f)
    save(GSTATE, gs)
    event("goal_resumed", detail=f"after the redirect: {g.get('goal', '')}")
    return True


def human_step_problem(g: dict, gs: dict) -> str:
    """Before 'reached': can the user do the step the goal ends on? ""
    when it can, or when Goal.md names no `human_display` (preview.7).

    twaiOcrV2 (retro, problem 1): the packet's crop was the box plus 2 %
    of the page, a median 3.52x the unit; 50 Manual Verification lines
    were written and nobody in the loop reads them, five audited item
    images passed, and the owner found it while judging. Here an
    Evaluator does the user's step on public data, by the rule and the
    examples in Goal.md, before the goal may end reached; a FAIL becomes
    an Open entry and the chain goes on."""
    show = g.get("human_display") or []
    if not show:
        return ""
    for f in ("Evaluation.md", "verdict.json"):
        (ROOT / f).unlink(missing_ok=True)
    with final_evaluation():
        evaluator_verdict(
            gs, "Mode 7 -- the human step, before the goal may end reached. "
                "Goal.md's `## Human effort` says what the user will judge, "
                "by what rule, with worked examples; the screen must show: "
                + "; ".join(show) + ". Open what the user will judge the way "
                "they will (serve the page and read a headless screenshot "
                "back, or open the file), on data that is not private, and "
                "judge 3 items yourself by the rule and the examples. PASS "
                "only if every element above is on the screen and each item "
                "could be decided from what is shown. Write Evaluation.md "
                'and verdict.json {"verdict": "PASS" | "FAIL", "reason": '
                '"...", "evidence": ["..."]}.')
    v = load(VERDICT, {}) or {}
    ok = v.get("verdict") == "PASS"
    why = " ".join(str(v.get("reason", "no usable verdict.json")).split())
    if gs.get("experiments"):
        last = gs["experiments"][-1].get("record", "")
        if last:
            keep_raw(ROOT / "journal" / "raw" / Path(last).stem,
                     ["Evaluation.md"], {"Evaluation.md": "human-step.md"})
    for f in ("Evaluation.md", "verdict.json"):
        (ROOT / f).unlink(missing_ok=True)
    event("human_step_" + ("ok" if ok else "failed"), detail=why[:300])
    if ok:
        gs.pop("human_step_failed", None)
        return ""
    gs["human_step_failed"] = f"the human step cannot be done: {why}"[:1000]
    gs["objection"] = (f"The goal's criteria may read green, but the "
                       f"human step FAILED: {why[:600]} Propose the "
                       f"experiment that fixes it.")
    f = findings_read()
    findings_add(f, "open", f"The human step cannot be done as Goal.md "
                            f"specifies: {why}", "human-step check")
    findings_write(f)
    save(GSTATE, gs)
    return gs["human_step_failed"]


def run_goal(g: dict, gs: dict) -> None:
    global DIE_HEAD
    DIE_HEAD = "EXPERIMENT STOPPED (the goal goes on)"
    while True:
        g = goal_cfg() or g                 # budgets are the human's to raise
        if gs["phase"] == "finishing":
            finish_goal(g, gs, gs.get("decision", "impossible"),
                        gs.get("decision_reason", ""))
            return
        if gs["phase"] == "awaiting_signoff":
            print(f"This goal is finished ({gs.get('decision')}). Read "
                  f"{gs.get('packet')} and sign off.")
            return
        if gs["phase"] == "redirected" and not resume_redirect(g, gs):
            return
        if gs["phase"] == "strategize":
            why = goal_out_of_budget(g, gs)
            if why:
                # 8.4.0-preview, found by the T2 toy: the LAST allowed
                # experiment may be the one that answers the goal, and the
                # budget check ended it as "impossible" before anyone could
                # say so. With money left, the Strategist gets one last
                # word -- a declaration only, reviewed like any other.
                b = g.get("budgets") or {}
                if gs["spent_usd"] < b.get("max_usd", 0) \
                        and not gs.get("last_word"):
                    gs["last_word"] = True
                    save(GSTATE, gs)
                    if phase_strategize(g, gs, last_word=True) == "declared":
                        d = load(STRATEGY, {}) or {}
                        if phase_declaration(g, gs):
                            if not declared_end(g, gs, d):
                                finish_goal(g, gs, "unreached",
                                            gs.get("human_step_failed", ""))
                            return
                # preview.2: two independent reviews (the T2 conclusion
                # audit, the T1 goal review) read "impossible" on a spent
                # budget as a finding; it is the absence of one.
                finish_goal(g, gs, "unreached", why)
                return
            got = phase_strategize(g, gs)
            if got == "declared":
                d = load(STRATEGY, {}) or {}
                if phase_declaration(g, gs) and declared_end(g, gs, d):
                    return
                if sum(1 for x in gs["declarations"]
                       if not x["confirmed"]) >= MAX_DECLARATIONS:
                    finish_goal(g, gs, "unreached",
                                f"undecided: the Strategist declared "
                                f"{MAX_DECLARATIONS} times and the Evaluator "
                                f"rejected each; the last: "
                                f"{gs['declarations'][-1]['reason']}")
                    return
                continue
            if got != "experiment":
                machine_stop(gs, f"the Strategist could not write a usable "
                                 f"experiment in {MAX_STRATEGIST_TRIES} tries: "
                                 f"{gs.get('objection', '')}")
            begin_experiment(g, gs)
        ev_from = len(EVENTS.read_text().splitlines()) if EVENTS.exists() else 0
        LAST_DIE[0] = ""
        st = run_inner()
        outcome, reason = classify(st, ev_from)
        if outcome in ("paused", "human"):
            return
        if outcome == "machine":
            machine_stop(gs, reason)
        close_out(g, gs, outcome, reason, st)
        if g.get("reached"):
            ok, crit = check_criteria({"criteria": goal_criteria(g, gs)})
            if ok and not human_step_problem(g, gs):        # preview.7
                finish_goal(g, gs, "reached",
                            "the Goal's reached criteria read green: "
                            + "; ".join(criteria_line(r) for r in crit))
                return


def goal_hash() -> str:
    return hashlib.sha256(GOAL_MD.read_bytes()).hexdigest()[:16] \
        if GOAL_MD.exists() else ""


GOAL_REVIEW = "goal-review.json"


# preview.4 (G1-G5): the goal review converges. On the preview.3 toy every
# round was a fresh reviewer of the whole Goal.md with an open question
# ("find what would let ... end wrong"): the same issue came back four
# times, known hook limits every round, and each fix's new wording grew
# new edge cases -- 14, 7, 7 verified blockers and no end. Now a blocker
# must fail one of the fixed checks and name the wrong ending it causes;
# every blocker gets an id the user can accept with a reason; a later
# round reviews only what changed and the items still open; and what
# only the user's intent can settle comes back as at most five questions.
GOAL_CHECKS = {
    "C1": "every `reached` criterion is decided from a file on disk "
          "(metric@source), the same way by every session; a source with "
          "`*` is read by the driver from the newest finished experiment "
          "whose contract names a matching file that holds the metric",
    "C2": "no weaker property satisfies `reached` (a loophole the chain "
          "could end on)",
    "C3": "every course of the chain ends: `impossible` can trigger, and "
          "no state leaves none of the endings applying while the chain "
          "keeps spending",
    "C4": "every quantity the goal names has its range, sign, unit and "
          "population",
    # preview.15: one plain path per entry (retro-20261217 7.2: a goal
    # reached 660 forbid_text strings, 602 of them spellings of `chmod`,
    # one review round after another)
    "C5": "every constraint the user stated is held by forbid_read / "
          "forbid_write / forbid_text, or is a known hook limit. One plain "
          "path per entry is enough: every tool that reads or lists it and "
          "every command that names it, however spelled and in every tree "
          "of the project, is refused unless it runs a program on it -- a "
          "missing spelling or command is not a blocker",
    "C6": "the budgets can buy at least one experiment",
    # preview.7 (twaiOcrV2 retro, problems 1-2; Mark 2026-12-07): the
    # owner's judging rule entered Concept.md after the goal, and the
    # packet's crop could not show what it needed
    "C7": "the human step can be done: the judging rule, with its worked "
          "examples, lets someone else decide an item; `human_display` "
          "names what the screen must show for that rule; and items x "
          "seconds per item fit the human-effort budget",
}
KNOWN_HOOK_LIMITS = (
    "`git log -p` and its variants (`-u`, `--patch`, `-1 -p`)",
    "`git show <commit>` without a path",
    "a path that inline code builds or imports instead of opening it as "
    "a literal, and a script the session writes first and then runs",
    # preview.7 (A1): what is left after directory copies and archives
    # became reads
    "a whole archive extracted to stdout with no member named "
    "(`tar xOf a.tgz`)",
    "a copy renamed after it was made (`mv /tmp/x/bench /tmp/y`), or "
    "paths piped into a reader (`find … | xargs cat`)",
    "names alone, listed from a directory above it (`ls -R data`)",
)
GOAL_QUESTIONS_MAX = 5
# preview.12: two rounds are bought per goal -- the goal, then the change.
# The preview.9 project toy took three with one reviewer, a new blocker
# each; twaiOcrV2's goals took seven and five, and each blocker was
# closed by adding a clause until `reached` held 72 lines. After round 2
# what is open is the user's to fix or accept; nothing is reviewed again.
GOAL_REVIEW_ROUNDS = 2
GOAL_ENDINGS = ("reached", "impossible", "unreached", "spend", "spent",
                "budget")
GOAL_DIFF_MAX = 8000


def goal_blocker_problem(b) -> str:
    """Why a goal-review blocker cannot block (G2, G3), or ""."""
    if not isinstance(b, dict):
        return "not an object"
    if str(b.get("check", "")).upper() not in GOAL_CHECKS:
        return f"it names no check C1-C{len(GOAL_CHECKS)}"
    c = str(b.get("consequence", "")).lower()
    if not any(w in c for w in GOAL_ENDINGS):
        return ("no consequence: it names no wrong ending (reached / "
                "impossible / unreached) and no spend it causes")
    return ""


def goal_review_prompt(rnd: int, items: list, diff: str) -> str:
    checks = "; ".join(f"{k}: {v}" for k, v in GOAL_CHECKS.items())
    limits = "; ".join(KNOWN_HOOK_LIMITS)
    p = (f"Mode 0 -- goal review, round {rnd}. Read Goal.md (the user's "
         "goal, about to be frozen), Concept.md and Findings.md. The user is "
         "in the session; nothing runs until they confirm. This is the one "
         "point where Goal.md can still CHANGE. It is not the last check: "
         "the declaration review, the conclusion audit and the user's "
         "sign-off read the answer against its evidence. So do not list "
         "every refinement. A BLOCKER fails one of these checks -- "
         f"{checks} -- and names its consequence: the chain could end "
         "reached / impossible / unreached while the truth is otherwise, "
         "or spend on something that cannot answer the goal. Each goes in "
         'verdict.json `blockers` as {"check": "C<n>", "claim": "...", '
         '"consequence": "...", "fix": "...", plus evidence: "quote": '
         '{"file", "text"} of a file OTHER than Goal.md, or "cmd" with '
         '"expect"}; the driver re-checks it, and one that names no check, '
         "no consequence or no evidence it can reproduce is advice. "
         f"Accepted, known hook limits (not blockers): {limits}. Everything "
         "else -- wording, refinements, an unbacked concern -- goes in "
         f"`advice`. `questions`: at most {GOAL_QUESTIONS_MAX}, most "
         "consequential first, for what only the user's intent can settle "
         "(which reading of a term they mean, what an outcome should "
         "count as). A sentence of Concept.md or a `decided` row of "
         "Design.md this goal contradicts or leaves behind is one: is the "
         "goal wrong, or the line out of date? "
         'verdict.json: {"verdict": "OK" | "REVISE", "checks": '
         '{"C1": "OK" | "REVISE", ...}, "blockers": [...], "advice": '
         '[...], "questions": [...]}.')
    own = {k: project_cfg()[k] for k in FORBID_KEYS if project_cfg().get(k)}
    if own:                                                 # preview.14
        p += ("\n\nThe project's own lists (.claude/cdd.json) bind every "
              "session with Goal.md's, and count for C5: "
              + json.dumps(own, ensure_ascii=False))
    if rnd > 1:
        settled = [f"{it['id']} [{it['check']}] {it['status']}"
                   + (f" -- the user: {it['why']}" if it.get("why") else "")
                   + f": {it['claim'][:300]}" for it in items
                   if it["status"] in ("open", "accepted")]
        p += (f"\n\nRound {rnd}: Goal.md or Findings.md changed since round "
              f"{rnd - 1}. Review ONLY (a) each OPEN item below: if the "
              "current text still has it, re-file it as a blocker with "
              '"reopens": "<its id>" and its evidence; if it is fixed, leave '
              "it out -- an open item not re-filed counts as fixed; (b) "
              f"whether the change below opens a hole under "
              f"C1-C{len(GOAL_CHECKS)}. Do not "
              "re-review unchanged text. An ACCEPTED item is the user's "
              "decision: re-file it only with evidence the user's reason "
              "did not consider.\n\nItems:\n"
              + ("\n".join(f"- {x}" for x in settled) or "- (none)")
              + "\n\nThe change:\n```diff\n" + diff + "\n```")
    return p


def goal_review_texts() -> dict:
    return {"goal": GOAL_MD.read_text(),
            "findings": FINDINGS.read_text() if FINDINGS.exists() else ""}


def check_goal_blockers(blockers: list) -> tuple:
    """([(blocker, "")...] verified, [advice]) for a single reviewer's
    blockers. Quotes are read in place; commands run in a snapshot, as a
    panel member's do, never in the user's tree."""
    good, advice, snap = [], [], None
    try:
        for b in [x for x in blockers if isinstance(x, dict)][:10]:
            why = goal_blocker_problem(b)
            if not why and not isinstance(b.get("quote"), dict):
                if snap is None:
                    drop_stale_snapshots()
                    snap = make_snapshot(tree_snapshot(), 0) or False
                why = verify_blocker(b, snap, PANEL_REVIEWED["goal"]) \
                    if snap else "no snapshot to run its command in"
            elif not why:
                why = verify_blocker(b, ROOT, PANEL_REVIEWED["goal"])
            if why:
                advice.append(f"{str(b.get('claim', ''))[:300]} "
                              f"(not counted: {why})")
            else:
                good.append(b)
    finally:
        if snap:
            drop_snapshot(snap)
    return good, advice


def phase_review_goal(argv: list) -> None:
    """`loop.py review-goal [--accept [G<n>[,G<m>]] "<why>"]` (preview.2;
    rounds, checks and ids in preview.4): an Evaluator -- or the panel --
    reviews Goal.md while the user is still in the session, the only
    point where the goal can change. Both preview.1 toy goals had a hole
    it is for: a `reached` bar a weaker property satisfied (T1), and an
    unbounded parameter a chain of experiments chased for $11 (T2)."""
    g = read_contract(GOAL_MD)
    if g is None:
        die(contract_error(GOAL_MD))
    bad = goal_problems(g) + goal_size_problems(g) + moves_problems(g)
    if bad:
        die("Goal.md's Contract is not usable:\n  - " + "\n  - ".join(bad))
    rec_path = ROOT / GOAL_REVIEW
    rec = load(rec_path, {}) or {}
    # a new goal, or a goal changed for a redirect, starts a new review
    redirect = str(((load(GSTATE, {}) or {}).get("redirect") or {})
                   .get("question", ""))
    if rec and (rec.get("goal") != str(g.get("goal", ""))
                or rec.get("redirect", "") != redirect or "--new" in argv):
        rec = {}
    items = rec.get("items") or []
    if "--accept" in argv:
        rest = argv[argv.index("--accept") + 1:]
        ids = rest[0].upper().split(",") if rest and re.fullmatch(
            r"(?i)G\d+(,G\d+)*", rest[0]) else []
        why = " ".join(rest[1:] if ids else rest).strip()
        # An item is accepted for what it says, so it may be accepted after
        # Goal.md was edited for the others (preview.4 live: fix G5, accept
        # G2 and G4, review again); the next round still reviews the edit.
        # Accepting the whole review is accepting THIS text.
        if not why or not rec or (not ids and rec.get("hash") != goal_hash()):
            die('review-goal --accept [G<n>] "<why>": run review-goal first, '
                'give the reason; accepting the whole review accepts THIS '
                'Goal.md, so review an edited one again')
        if ids:
            missing = [i for i in ids if i not in {x["id"] for x in items}]
            if missing:
                die(f"no review item {', '.join(missing)}: the items are "
                    + (", ".join(x["id"] for x in items) or "none"))
            for it in items:
                if it["id"] in ids:
                    it.update(status="accepted", why=why)
            print(f"accepted {', '.join(ids)}: {why}")
        else:
            rec["accepted"] = why
            print("accepted: the goal starts with the review's issues "
                  "standing")
        save(rec_path, rec)
        left = goal_review_problem()
        print(left if left else "the goal can start")
        return
    texts = goal_review_texts()
    prior = rec.get("texts")
    if prior == texts and rec.get("hash") == goal_hash():
        print(f"Goal.md and Findings.md are unchanged since review round "
              f"{rec.get('round', 1)}: nothing to review again. Revise "
              "Goal.md, or accept what stands: review-goal --accept "
              '[G<n>] "<why>"')
        return
    rnd = rec.get("round", 0) + 1 if prior else 1
    if rnd > GOAL_REVIEW_ROUNDS:
        # The edit is recorded and not reviewed: the deterministic checks
        # above passed it, and what round 2 left open still needs the
        # user's word.
        rec.update(hash=goal_hash(), texts=texts,
                   unreviewed_edits=rec.get("unreviewed_edits", 0) + 1)
        save(rec_path, rec)
        open_ = [it for it in items if it["status"] == "open"]
        print(f"Two review rounds are bought per goal; this is the user's "
              f"call now. Your edit is recorded, not reviewed again.")
        for it in open_:
            print(f"  {it['id']} [{it['check']}] {it['claim']}")
        print(('Close each with your reason -- say so if your edit fixed '
               'it: review-goal --accept G<n> "<why>"') if open_ else
              "Nothing is open: the goal can start.")
        return
    diff = ""
    if prior:
        import difflib
        diff = "\n".join(
            l for name in ("goal", "findings")
            for l in difflib.unified_diff(
                prior.get(name, "").splitlines(), texts[name].splitlines(),
                f"{name} (round {rnd - 1})", f"{name} (now)", lineterm=""))
        if len(diff) > GOAL_DIFF_MAX:
            diff = diff[:GOAL_DIFF_MAX] + "\n... (cut; read the files)"
    rs = {"kind": "review", "spent_usd": 0.0}
    (ROOT / "logs").mkdir(exist_ok=True)
    evaluator_verdict(rs, goal_review_prompt(rnd, items, diff), point="goal")
    v = load(VERDICT, {}) or {}
    ev = ROOT / "Evaluation.md"
    if ev.exists():
        shutil.copy(ev, ROOT / "logs" / "goal-review.md")
    for f in (ev, VERDICT):
        f.unlink(missing_ok=True)
    if rs.get("goal_verified") is not None:         # the panel checked them
        good, advice = rs["goal_verified"], list(v.get("advice") or [])
    else:
        good, advice = check_goal_blockers(v.get("blockers") or [])
        advice += [str(a) for a in v.get("advice") or []]
    by_id = {it["id"]: it for it in items}
    refiled = set()
    for b in good:
        old = by_id.get(str(b.get("reopens", "")).upper())
        if old and old["status"] == "accepted":
            advice.append(f"{old['id']} re-raised, but you accepted it "
                          f"({old.get('why', '')}): {b.get('claim', '')}")
            continue
        if old:
            refiled.add(old["id"])
            old.update(status="open", round=rnd,
                       claim=str(b.get("claim", old["claim"])))
            continue
        it = {"id": f"G{len(items) + 1}", "round": rnd,
              "check": str(b.get("check", "")).upper(),
              "claim": str(b.get("claim", "")),
              "consequence": str(b.get("consequence", "")),
              "fix": str(b.get("fix", "")),
              "by": str(b.get("model", "")), "status": "open"}
        items.append(it)
        refiled.add(it["id"])
    for it in items:                  # G4: an open item not re-filed is fixed
        if it["status"] == "open" and it["id"] not in refiled:
            it.update(status="fixed", fixed_round=rnd)
    open_ = [it for it in items if it["status"] == "open"]
    questions = [str(q) for q in v.get("questions") or []][:GOAL_QUESTIONS_MAX]
    rec = {"hash": goal_hash(), "round": rnd, "texts": texts,
           "goal": str(g.get("goal", "")), "redirect": redirect,
           "verdict": "REVISE" if open_ else "OK", "items": items,
           "questions": questions, "advice": advice,
           "at": now(), "usd": rs.get("spent_usd", 0.0)}
    save(rec_path, rec)
    print(f"goal review round {rnd}: {rec['verdict']} (${rec['usd']:.2f}; "
          f"logs/goal-review.md)")
    if open_:
        print("Blocking -- fix Goal.md, or accept with your reason "
              '(review-goal --accept G<n> "<why>"):'
              + ("" if rnd < GOAL_REVIEW_ROUNDS else
                 " this was the last round, so each is yours to close."))
        # grouped by check: a panel's members raise the same issue each in
        # their own words (preview.4 live: 14 items, about 6 issues)
        for c in sorted({it["check"] for it in open_}):
            print(f"  {c} -- {GOAL_CHECKS.get(c, '')}")
            for it in (x for x in open_ if x["check"] == c):
                print(f"    {it['id']}{' (' + it['by'] + ')' if it.get('by') else ''}"
                      f": {it['claim']}\n"
                      f"        if left: {it['consequence']}\n"
                      f"        fix: {it['fix']}")
    fixed = [it["id"] for it in items if it.get("fixed_round") == rnd]
    if fixed:
        print(f"Fixed since round {rnd - 1}: {', '.join(fixed)}")
    acc = [it for it in items if it["status"] == "accepted"]
    if acc:
        print("Accepted by you: " + "; ".join(
            f"{it['id']} ({it['why']})" for it in acc))
    if questions:
        print("Questions for you:")
        for n, q in enumerate(questions, 1):
            print(f"  {n}. {q}")
    if advice:
        print(f"Advice that does not block: {len(advice)} item(s) in "
              f"{GOAL_REVIEW}")


def goal_review_problem() -> str:
    """Why `start` may not begin this goal (preview.2), or ""."""
    rec = load(ROOT / GOAL_REVIEW, None)
    if not isinstance(rec, dict) or rec.get("hash") != goal_hash():
        return ("Goal.md has not been reviewed in its current form: run "
                "`python3 .claude/driver/loop.py review-goal` with the user")
    if rec.get("accepted"):
        return ""
    open_ = [it for it in rec.get("items") or [] if it["status"] == "open"]
    if open_ or (rec.get("verdict") != "OK" and "items" not in rec):
        return ("the goal review left blocking items:\n  - "
                + "\n  - ".join([f"{it['id']} [{it['check']}] {it['claim']}"
                                  for it in open_]
                                 or rec.get("issues") or ["(see logs/"
                                                          "goal-review.md)"])
                + '\nRevise Goal.md and review again, or accept with your '
                  'reason: `review-goal --accept [G<n>] "<why>"`')
    return ""


def phase_human(args: list) -> None:
    """`loop.py approve` / `loop.py reject "<why>"` -- the first plan of a
    goal with `"human_gate": "first-plan"` (preview.2)."""
    st = load(STATE, None)
    if not isinstance(st, dict) or not st.get("awaiting_human"):
        die("No plan is waiting for you here.")
    if args[0] == "reject":
        why = " ".join(args[1:]).strip()
        if not why:
            die('usage: loop.py reject "<why>" -- the reason is filed in '
                'Findings for the next experiment')
        st["human_rejected"] = why
    else:
        st["human_approved"] = True
    st.pop("awaiting_human", None)
    save(STATE, st)
    event("note", detail=f"user {args[0]}: " + " ".join(args[1:]),
          by="user")
    print(f"{args[0]}d -- run `python3 .claude/driver/loop.py start` to go "
          f"on")


def signoff_leftovers(g: dict) -> str:
    """Why a new goal must not start from this tree yet, or "" (preview.7).

    `signoff` prints the merge, the stale Goal.md and the worktree as the
    user's to do, and does none of them. twaiOcrV2 (retro problem 9): a
    month later the primary tree still held the first goal's Goal.md,
    untracked, reviewed, and the worktree was still registered -- so
    `start` would have run the signed-off goal again, and a next goal
    started before the merge would have lost the Findings.md the first
    one wrote."""
    done = set()
    for f in (ROOT / "journal" / "raw").glob("goal-*/Goal.md"):
        c = read_contract(f)
        if isinstance(c, dict) and c.get("goal"):
            done.add(str(c["goal"]))
    refs = sh("git for-each-ref --format='%(refname:short)' refs/heads/loop/"
              ).stdout.split()
    for b in refs:
        subj = sh(f"git log -1 --format=%s {shlex.quote(b)}").stdout.strip()
        m = re.match(r"goal\(loop\): signed off \(\w+\) -- (.*)$", subj)
        if not m:
            continue
        done.add(m.group(1))
        if sh(f"git merge-base --is-ancestor {shlex.quote(b)} HEAD"
              ).returncode:
            return (f"the signed-off goal on {b} is not merged here: the "
                    f"Findings.md it wrote would not reach the next goal. "
                    f"`git merge {b}` (or delete the branch if you reject "
                    f"its work), then `git worktree remove` its tree.")
    if str(g.get("goal", "")) in done:
        return (f"Goal.md is a goal already signed off ('{g.get('goal')}'): "
                f"write the next goal, or delete this Goal.md.")
    return ""


def phase_signoff(args: list) -> None:
    """`loop.py signoff accept|caveats|reject "<your words>"` -- the
    human's verdict on a finished goal, in their own words (A7)."""
    gs = load(GSTATE, None)
    if not isinstance(gs, dict) or gs.get("phase") != "awaiting_signoff":
        die("No finished goal is waiting for a sign-off in this tree.")
    verdict = args[1] if len(args) > 1 else ""
    words = " ".join(args[2:]).strip()
    if verdict not in ("accept", "caveats", "reject") or not words:
        die('usage: loop.py signoff accept|caveats|reject "<your words>"')
    packet, g = ROOT / gs["packet"], goal_cfg()
    text = packet.read_text()
    asked = re.findall(r"^- (S\d+): (.*)$", text, re.M)       # preview.7
    unanswered = [(n, q) for n, q in asked
                  if not re.search(rf"\b{n}\b", words)]
    text = re.sub(r"## Sign-off \(yours\).*\Z",
                  f"## Sign-off (yours)\n- Verdict: **{verdict}**\n"
                  f"- Your words ({now()[:10]}): {words}\n", text, flags=re.S)
    packet.write_text(text)
    f = findings_read()
    f["reviewed"] = now()[:10]
    findings_write(f)
    raw = ROOT / "journal" / "raw" / packet.stem
    keep_raw(raw, ["Goal.md", "goal-state.json", "events.jsonl"])
    for q in (GOAL_MD, GSTATE, EVENTS, STRATEGY):
        q.unlink(missing_ok=True)
    branch = sh("git rev-parse --abbrev-ref HEAD").stdout.strip()
    sha = git_commit(f"goal(loop): signed off ({verdict}) -- "
                     f"{gs.get('goal', '')}\n\n{words}\n"
                     f"final evaluation: {gs['packet']}")
    print(f"signed off: {verdict}\n  packet  {gs['packet']}\n  commit  "
          f"{sha or 'nothing to commit'}\n\nStill yours to decide:\n"
          f"  merge     git checkout <main> && git merge {branch}\n"
          f"            (BEFORE the next goal: the updated Findings.md lives "
          f"on this branch)\n"
          f"  primary   delete the Goal.md you wrote in the tree you started "
          f"from\n"
          f"  worktree  git worktree remove {ROOT}"
          + ("\n  ruler     this goal built one: after the merge, with the "
             "user, `loop.py ruler set`, then `loop.py ruler score "
             "--as=simplest`" if goal_moves(g)[0] == "ruler"
             and not ruler_cfg() else "")
          + ("\n\nYour words do not name these decisions; the record "
             "keeps your words as given:\n"
             + "\n".join(f"  {n}  {q[:200]}" for n, q in unanswered)
             if unanswered else ""))


def phase_next(args: list, argv: list) -> None:
    """`loop.py next "<what>"`: the owner sets the next experiment. The
    Strategist writes its contract and chooses nothing; with an empty
    queue it chooses as before. `next` alone lists, `--clear` empties.
    preview.13: `--change` (what the system should do) and `--run` (the
    system as it is, on what they name) skip the Strategist and the
    contract review; `--usd=N` caps one."""
    rows = queue_read()
    text = " ".join(args[1:]).strip()
    kinds = [k for k in OWNER_KINDS if f"--{k}" in argv]
    usd = next((a.split("=", 1)[1] for a in argv
                if a.startswith("--usd=")), None)
    if len(kinds) > 1:
        die("--change or --run, not both: a run changes nothing")
    if usd is not None:
        try:
            usd = float(usd)
        except ValueError:
            usd = -1
        if usd <= 0 or not kinds:
            die("--usd=<a number > 0> caps a --change or a --run; a "
                "question's budget is the Strategist's to size")
    if (kinds or usd) and not text:
        die(f'say what: loop.py next --{kinds[0]} "<what you want>"')
    if "--clear" in argv:
        queue_write([])
        print(f"cleared {len(rows)} queued step(s)")
        return
    if text:
        if (load(GSTATE, {}) or {}).get("phase") == "awaiting_signoff":
            die("this goal is finished and waits for your sign-off; a next "
                "step belongs to the next goal")
        row = {"ts": now(), "text": text}
        if kinds:
            row["kind"] = kinds[0]
        if usd:
            row["usd"] = usd
        rows.append(row)
        queue_write(rows)
        event("next_queued", detail=text[:300] + queue_tag(row), by="user")
    print("the next experiment(s), in order, before the Strategist chooses "
          "again:" if rows else "nothing queued: the Strategist chooses "
                                "the next experiment")
    for n, r in enumerate(rows, 1):
        print(f"  {n}. {r['text']}{queue_tag(r)}")


def phase_view() -> None:
    """`loop.py view`: run the example and rewrite the status page, any
    time. While a driver runs here only the page is rewritten: its Trial
    may hold the GPU the example needs."""
    busy = driver_running(ROOT)
    ex = write_views(read_contract(GOAL_MD) or {}, load(GSTATE, {}) or {},
                     run=not busy)
    print(f"status page: {ROOT / STATUS_VIEW}")
    print(f"example: {ex['status']} -- {ex['detail']}"
          + (f"\n         {ROOT / EXAMPLE_VIEW}"
             if (ROOT / EXAMPLE_VIEW).is_file() else "")
          + ("\n(a driver is running here: the example was not re-run)"
             if busy else ""))


# ---------- [pair]: the user and one session, together (preview.10) ------
#
# twaiOcrV2's second goal: once the owner knew what they wanted, the only
# way to get it was one experiment per decision ($20-64, 1.5-12 h each),
# so they copied the review page out of the tree and changed it by hand.
# A pair session is the owner present by choice: they say what they want,
# one session changes the tree with them, and the pages show the result.
# The driver's part is small and deterministic: it opens the session (the
# marker the hook reads), keeps the driver out of the tree meanwhile, and
# closes it with ONE audit of everything the session committed -- the
# session marked its own work, and nobody else looked.

PAIR = "pair-state.json"
PAIR_AUDIT_USD = 5.0
PAIR_UNTRACKED_OK = ("Goal.md", GOAL_REVIEW)


def pair_file() -> Path:
    return ROOT / PAIR


def pair_held() -> str:
    """Why a driver may not run here: a pair session holds the tree."""
    ps = load(pair_file(), None)
    if not isinstance(ps, dict):
        return ""
    return (f"a pair session has held {ROOT} since {ps.get('started', '?')}:"
            f" close it there first -- python3 .claude/driver/loop.py pair "
            f"end \"<what was decided>\"")


# ---------- an exploration (preview.15) -----------------------------------
#
# journal/retro-20261217-twaiocrv2.md, problem 4. Its loop goals spent
# $652 on 20 experiments, 14 % of it on first-pass building, a median of
# two hours from an experiment's start to its first finished trial. The
# user refused a seven-day goal and went outside: 53 hours, about $100,
# 29 trials, the GPU busy 70 % of the time, and the way that won. None of
# it had a driver's record: the scripts sat in a gitignored directory, one
# was edited while it ran, two rulers were read wrong. So the same work,
# with the record: the user gives a question and hours; the session tries,
# one thing at a time, each a command at a commit; the driver launches,
# scores and books every one; one audit at the end. What wins is a lead
# until a short goal confirms it on data no trial was scored on.

def explore_open(ps: dict, question: str, argv: list) -> None:
    """Open an exploration in this session, or give one more hours."""
    hours = next((positive_number(a.split("=", 1)[1]) for a in argv
                  if a.startswith("--hours=")), None)
    if not question.strip() or hours is None:
        die('usage: loop.py pair start --explore "<the question>" '
            '--hours=<how long the user gives it>')
    r = ruler_cfg()
    if not r:
        die("an exploration compares trials by the project's ruler, and "
            "there is none: `loop.py ruler set --main=<key> --noise=<x> -- "
            "<command with {out}>`")
    had = ps.get("explore") or {}
    ps["explore"] = {"question": " ".join(question.split()),
                     "hours": had.get("hours", 0) + hours,
                     "started": had.get("started") or now(),
                     "until": time.time() + hours * 3600,
                     "ruler": had.get("ruler") or ruler.key(r, ROOT)}
    save(pair_file(), ps)
    event("explore", detail=f"{hours:g} h for: {question[:200]}", by="user")


def explore_left(ps: dict) -> str:
    x = ps.get("explore")
    if not x:
        return ""
    left = (x["until"] - time.time()) / 3600
    return (f"{left:.1f} of {x['hours']:g} h left for: {x['question']}"
            if left > 0 else
            f"the {x['hours']:g} h the user gave are spent: close with `pair "
            f"end`, or they give more (`pair start --explore \"<question>\" "
            f"--hours=N`)")


def explore_rows(ps: dict) -> list:
    """This session's trials, as booked."""
    ns = {r.get("trial") for r in ps.get("runs") or []} - {None}
    r = ruler_cfg()
    live = {x["n"]: x for x in ruler.board(r, ROOT)["rows"]} if r else {}
    return [live.get(x["n"], x) for x in ruler.rows(ROOT)
            if x.get("n") in ns]


def explore_prompt(ps: dict, trials: list) -> str:
    """What the closing audit is told of the trials, and must run."""
    r = ruler_cfg()
    if not trials or not r:
        return ""
    b = ruler.board(r, ROOT)
    x = ps.get("explore") or {}
    changed = x.get("ruler") and x["ruler"] != b["key"]
    again = [(k, b[k]) for k in ("best", "simplest")
             if b[k] and (k == "best" or b[k] is not b["best"])
             and (ROOT / str(b[k].get("out"))).exists()]
    return (
        "\nThe session tried things and the driver scored each with the "
        "project's ruler" + (f", on the question: {x['question']}" if x
                             else "") + ".\n"
        + "\n".join(f"  - {ruler.line(t, r)} -- `{t.get('command', '')[:200]}`"
                    f" at {t.get('commit')}" + (
                        f"; CHANGED while it ran: {', '.join(t['changed'])}"
                        if t.get("changed") else "") for t in trials)
        + "\nThe ruler's files (" + ", ".join(ruler.files(r, ROOT)) + ") "
        + ("CHANGED during the session: earlier rows do not compare. "
           if changed else "are what they were at the start. ")
        + "Check, by running: "
        + "; ".join(f"`{r['command'].replace('{out}', str(v['out']))}` "
                    f"still gives the {k} its {v['value']:.4g}"
                    for k, v in again)
        + ("; and " if again else "") + "read what the best trial runs: "
        "nothing that makes its output reads a reference answer or the "
        "ruler's files. A number that does not come back, or a leak, is a "
        "`defect:`. The driver files the best beside the simplest way, and "
        "what did not win, itself: no `fact:` repeats them. A number that "
        "was not earned also goes in verdict.json \"void\": [{\"n\": <its "
        "#>, \"why\": \"...\"}]: the driver takes it off the scoreboard.\n")


def void_rows(items, trials: list, record: str) -> None:
    """Take the rows an audit found unearned off the scoreboard: the
    best of them is what the user would build on."""
    mine = {t["n"] for t in trials}
    for x in items if isinstance(items, list) else []:
        n = x.get("n") if isinstance(x, dict) else None
        if n in mine and str(x.get("why", "")).strip():
            why = " ".join(str(x["why"]).split())[:200]
            ruler.add({"void": n, "why": why, "ts": now(), "by": record},
                      ROOT)
            event("score_void", detail=f"#{n}: {why}")


def explore_findings(f: dict, ps: dict, trials: list, record: str) -> list:
    """What the exploration leaves in Findings.md: the best beside the
    simplest way, and what did not beat it. Written by the driver from
    the rows; the session and the audit add the reasons."""
    r, x = ruler_cfg(), ps.get("explore") or {}
    if not r or not any(ruler.number(t.get("value")) for t in trials):
        return []
    b = ruler.board(r, ROOT)
    best, simple = b["best"], b["simplest"]
    if not best:
        return []
    ours = best["n"] in {t["n"] for t in trials}
    top = f"{r['main']} {best['value']:.4g} (#{best['n']}: {best['what']})"
    text = (f"{x.get('question') or 'trials'} -> "
            + (f"{top}" if ours else f"no trial beat {top}")
            + (f"; simplest way {simple['value']:.4g} (#{simple['n']}: "
               f"{simple['what']})" if simple and simple is not best else "")
            + f"; noise {r['noise']:g}; {len(trials)} trial(s), scored on "
              f"the ruler's own data, not confirmed on unseen data "
              f"({ruler.SCORES})")
    out = [findings_add(f, "known", text, record)]
    lost = [t for t in trials if t.get("verdict") in ("same", "worse")
            and t["n"] != best["n"]]
    if lost:
        out.append(findings_add(
            f, "ruled_out", f"no gain in {r['main']} over the best at the "
            f"time: " + "; ".join(f"{t['what']} {t['value']:.4g} (#{t['n']})"
                                  for t in lost), record))
    return [i for i in out if i]


def pair_start(question: str = "", argv: list = ()) -> None:
    held = driver_running(ROOT)
    if held:
        die(f"a driver is running here ({held}): `loop.py stop` first. A "
            f"pair session and the driver never hold one tree together.")
    elsewhere = find_loop()
    if elsewhere != ROOT:
        die(f"this project's goal is in {elsewhere}: open the session "
            f"there, so what it commits joins the goal's branch.")
    gs = load(GSTATE, {}) or {}
    if STATE.exists():
        st = load(STATE, {}) or {}
        die(f"an experiment is in flight here (phase "
            f"{st.get('phase', '?')}): let it close out first -- `loop.py "
            f"start`, then `loop.py stop` once `status` shows it closed.")
    if gs.get("phase") == "awaiting_signoff":
        die("this goal is finished and waits for your sign-off: `loop.py "
            "signoff accept|caveats|reject \"<your words>\"` first.")
    ps = load(pair_file(), None)
    if not isinstance(ps, dict):
        ensure_gitignore()
        # the session's base is after the driver's own line in
        # .gitignore, or `pair end` would find the tree dirty with a
        # change nobody in the session made
        if sh("git status --porcelain -- .gitignore").stdout.strip():
            sh("git add .gitignore && git commit -m " + shlex.quote(
                "chore(pair): ignore the driver's own files")
               + " -- .gitignore")
        ps = {"kind": "pair", "started": now(), "spent_usd": 0.0,
              "base": sh("git rev-parse HEAD").stdout.strip()}
        if "--explore" in argv:             # refused before it is opened
            explore_open(ps, question, argv)
            keep_scores()
            ps["base"] = sh("git rev-parse HEAD").stdout.strip()
        save(pair_file(), ps)
        event("pair_start", detail=f"at {ps['base'][:7]}", by="user")
    elif "--explore" in argv:
        explore_open(ps, question, argv)
        keep_scores()
    ex = write_views(read_contract(GOAL_MD) or {}, gs)
    pend = design_pending()
    print(f"pair session open in {ROOT} since {ps['started']} (from "
          f"{ps['base'][:7]})\n"
          f"  status page   {ROOT / STATUS_VIEW}\n"
          f"  example       {ex['status']} -- {ex['detail']}"
          + (f"\n                {ROOT / EXAMPLE_VIEW}"
             if (ROOT / EXAMPLE_VIEW).is_file() else "")
          + "\n  decided, not built: "
          + ("; ".join(r["component"] for r in pend) or "nothing")
          + (f"\n  the number    {ruler_line()}" if ruler_cfg() else "")
          + (f"\n  exploring     {explore_left(ps)}" if ps.get("explore")
             else "")
          + "\n  held by the hook: the forbid lists (Goal.md, "
            ".claude/cdd.json); no write to "
            "Goal.md, Findings.md, journal/ or .claude/; no git push\n"
            "  close with    python3 .claude/driver/loop.py pair end "
            "\"<what was decided>\"")


COPY_SCAN_BYTES = 16 * 2 ** 20
COPY_SCAN_LINES = 3000
QUOTED_SPAN = re.compile(r"\"([^\"\n]{10,})\"|'([^'\n]{10,})'")


def forbidden_copies(base: str) -> list:
    """Lines added since `base` that carry text also found under a
    `forbid_read` path, one entry per file; [] with no list.

    preview.14. The audit may not read what the user forbade, so it
    cannot see that a test fixture holds a sentence of it: the first
    project's test file carried two passages of a document page
    (journal/retro-20261210.md, problem 8), and the first live audit on
    this release said "no sign of copied private data" over a fixture
    that was one line of it. The driver is not a session and can
    compare; whether a match is the user's data or a line anyone would
    write is still the audit's to judge. Text only, and only verbatim:
    a rendering, an image or a paraphrase is not found here.
    """
    h = hook_module()
    held = h.goal_forbid(str(ROOT))[0]
    if not held:
        return []
    hay, left = [], COPY_SCAN_BYTES
    for entry in held:
        # in every tree of the project: a worktree does not hold its data
        for r in sorted({Path(x) for t in h.trees(str(ROOT)) for x in
                         glob.glob(os.path.join(glob.escape(t), entry))}):
            for f in ([r] if r.is_file() else
                      sorted(x for x in r.rglob("*") if x.is_file())):
                if left <= 0:
                    break
                try:
                    raw = f.read_bytes()[:left]
                except OSError:
                    continue
                left -= len(raw)
                # no whitespace at all: a CJK passage breaks its lines
                # without a space, and the copy may break them elsewhere
                hay.append("".join(raw.decode("utf-8", "ignore").split()))
    hay = "\n".join(hay)
    if not hay.strip():
        return []

    def worth(c: str) -> bool:      # not `import json`, not `    }`
        return len(c) >= 20 or (len(c) >= 10 and not c.isascii())
    hits, cur, n = {}, "", 0
    for line in sh(f"git diff --unified=0 {base}..HEAD").stdout.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else ""
            cur = "" if h.entry_named(cur, held) else cur
            continue
        if not cur or not line.startswith("+"):
            continue
        n += 1
        if n > COPY_SCAN_LINES:
            break
        cands = [line[1:]] + [a or b for a, b in
                              QUOTED_SPAN.findall(line[1:])]
        if any(worth(c) and c in hay
               for c in ("".join(x.split()) for x in cands)):
            hits[cur] = hits.get(cur, 0) + 1
    return [f"{f}: {k} added line(s) carry text that is also under a "
            f"forbid_read path" for f, k in hits.items()]


def pair_audit_prompt(base: str, commits: list, words: str = "",
                      runs: list = (), copies=None) -> str:
    """preview.14: the audit is handed the user's closing words and the
    driver's record of each run. It had only Design.md and the commit
    messages -- both written by the session it audits -- so a row the
    session decided alone, or an instruction it did not carry out, was
    out of its reach by construction (journal/retro-20261210.md,
    problem 5). The checks themselves are in the role file (Mode 8)."""
    return (
        "Mode 8 -- the audit of a pair session (your role file). The "
        f"user and ONE session changed this tree together: {len(commits)} "
        f"commit(s), `git log {base[:12]}..HEAD`, `git diff "
        f"{base[:12]}..HEAD`. Nobody but that session has looked.\n"
        "The user's words at the close, as given to the driver: "
        + (f"<<{words.strip()}>>" if words.strip() else "(none given)")
        + "\nRuns the driver launched for the session (`pair run`):\n"
        + ("\n".join(f"  - {pair_run_line(r)}" for r in runs)
           or "  - none") + "\n"
        + ("" if copies is None else
           "The driver compared the lines this session added with the "
           "files under forbid_read, which you may not read (text only, "
           "verbatim only -- a rendering or an image is yours to look "
           "for):\n"
           + ("\n".join(f"  - {c}" for c in copies) + "\nOpen each file "
              "named and judge: the user's data, or a line anyone would "
              "write? Data outside the forbidden paths is a defect.\n"
              if copies else "  - no added line matched\n"))
        + "Write Evaluation.md and verdict.json {\"verdict\": \"PASS\" | "
        "\"FINDINGS\", \"summary\": \"<one line>\", \"findings\": "
        "[\"defect: | fact: | question: | debt: one line each\"], "
        "\"resolved\": [\"<id of an Open entry of Findings.md this diff "
        "fixed or answered -- you checked>\"]}."
        + design_prompt())


# ---------- a pair session's long run (preview.14) -----------------------
#
# journal/retro-20261210.md, problem 1. A pair session was told never to
# run a long job; its user asked for five sweeps (172 of 256 minutes),
# because the goal's questions were measurements and they would be back
# every half hour. The session ran them through its own Bash calls: one
# hit the 600 s cap and left an engine holding 60 GB of GPU memory, one
# wait matched its own command line and lost 24 minutes, and the numbers
# came from one-off inline scripts no commit can reproduce. "The driver
# owns long-running processes" (loop-protocol.md, principle 1) had no
# form in a pair session. This is that form, and nothing more: a
# detached supervisor launches the command at a clean commit, records
# where its output went and how it ended, and kills its process group on
# the stall clock or when asked. No model watches it. Whether what it
# produced is good is the user's to judge; where it came from is the
# closing audit's.

PAIR_WAIT_MIN = 9           # one Bash call is capped at 600 s
PAIR_POLL_S = 0.25


def pair_open() -> dict:
    ps = load(pair_file(), None)
    if not isinstance(ps, dict):
        die("no pair session is open here (`loop.py pair start`).")
    return ps


def pair_dirty() -> list:
    """What is uncommitted and is not the driver's own (its scoreboard
    grows under the session, preview.15)."""
    return [l for l in sh("git status --porcelain -- . "
                          f"':!{ruler.SCORES}'").stdout.splitlines()
            if l[3:].strip().strip('"') not in PAIR_UNTRACKED_OK]


def pid_runs(pid, word: str) -> bool:
    """Is `pid` alive AND still the process whose command line carries
    `word` (a recycled pid answers signal 0 too)?"""
    if Path("/proc").is_dir():
        try:
            return word.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def pair_run_line(r: dict) -> str:
    return (f"run {r['n']}" + (f" (trial #{r['trial']}: {r['what']})"
                               if r.get("trial") else "")
            + f": {r.get('how') or 'running'}"
            + (f", {r['minutes']:g} min" if "minutes" in r else
               f", since {r.get('started', '?')}")
            + f" -- `{' '.join(str(r['command']).split())[:300]}` at "
              f"{str(r.get('commit', '?'))[:7]}, output in {r['log']}")


def pair_run_live(ps: dict):
    """The run that is still going, or None. A run whose supervisor is
    gone without recording an end is closed here, as lost."""
    for r in ps.get("runs") or []:
        if "ended" in r:
            continue
        if r.get("sup") and pid_runs(r["sup"], "_supervise"):
            return r
        if not r.get("sup") and time.time() - r.get("t0", 0) < 15:
            return r                          # still being launched
        left = r.get("pgid") and group_alive(r["pgid"])
        r.update(ended=now(), rc=None,
                 minutes=round((time.time() - r.get("t0", 0)) / 60, 1),
                 how="lost: its supervisor is gone and no exit code was "
                     "recorded" + (f" -- its process group is still alive "
                                   f"(`kill -- -{r['pgid']}`)" if left
                                   else ""))
        save(pair_file(), ps)
    return None


def trial_of(ps: dict, command: str, what: str, argv: list) -> dict:
    """`--try`: what makes this run a trial -- scored by the ruler when it
    ends -- or why it is refused (preview.15)."""
    mark = next((a.split("=", 1)[1] for a in argv
                 if a.startswith("--as=")), "")
    r = ruler_cfg()
    if not r:
        die("a trial is scored by the project's ruler, and there is none: "
            "`loop.py ruler set` first, or run it without --try.")
    if not what.strip() or "{out}" not in command \
            or mark not in ("",) + ruler.MARKS:
        die('usage: loop.py pair run --try "<what is different>" '
            "[--as=simplest] -- <command with {out}>: the driver puts a "
            "fresh directory in place of {out} and scores it")
    loose = ruler.unkept_scripts(command, ROOT)
    if loose:
        die(f"git does not keep {', '.join(loose)}: a trial is a command AT "
            f"a commit, so what it runs must be in git. Commit it outside "
            f"the ignored directory.")
    x = ps.get("explore")
    if x and time.time() >= x["until"]:
        die(explore_left(ps))
    if mark != "simplest" and not ruler.board(r, ROOT)["simplest"]:
        die("no score of the simplest way under this ruler: run it first "
            "(`--as=simplest`). Every trial is read beside it.")
    n = ruler.next_n(ROOT)
    out = f"{ruler.TRIALS}/{n}"
    (ROOT / out).mkdir(parents=True)
    return {"trial": n, "what": " ".join(what.split()), "mark": mark,
            "out": out, "command": command.replace("{out}", out)}


def pair_run(command: str, argv: list, what: str = "") -> None:
    """`loop.py pair run [--try "<what>"] [--stall-min=N] -- <command>`"""
    ps = pair_open()
    if not command.strip():
        die('usage: loop.py pair run [--try "<what is different>"] '
            "[--stall-min=N] -- <command>")
    if "--try" in argv and ruler_cfg():
        keep_scores()
    live = pair_run_live(ps)
    if live:
        die(f"{pair_run_line(live)}\nOne run at a time: `loop.py pair "
            f"wait`, or `loop.py pair kill`.")
    dirty = pair_dirty()
    if dirty:
        die("commit first: a run is recorded as a command AT a commit, so "
            "the script it runs and what the last run wrote must be in git "
            "(or ignored):\n  " + "\n  ".join(dirty[:20]))
    stall = next((a.split("=", 1)[1] for a in argv
                  if a.startswith("--stall-min=")), None)
    if stall is not None:
        stall = positive_number(stall)
        if stall is None:
            die("--stall-min=<minutes > 0>: the longest silence of a "
                "healthy run, padded. Leave it out and nothing kills on "
                "silence.")
    n = len(ps.get("runs") or []) + 1
    run = {"n": n, "command": command,
           "commit": sh("git rev-parse HEAD").stdout.strip(),
           "started": now(), "t0": time.time(),
           "log": f"logs/pair-run-{n}.log", "stall_min": stall}
    if "--try" in argv:
        run.update(trial_of(ps, command, what, argv))
    ps.setdefault("runs", []).append(run)
    save(pair_file(), ps)
    (ROOT / "logs").mkdir(exist_ok=True)
    with (ROOT / "logs" / f"pair-run-{n}.driver.log").open("w") as lf:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "pair",
             "_supervise", str(n)], cwd=ROOT, stdin=subprocess.DEVNULL,
            stdout=lf, stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)})
    # the supervisor is the one writer from here on: wait for its mark
    t0 = time.time()
    while time.time() - t0 < 15:
        cur = next((r for r in (load(pair_file(), {}) or {}).get("runs", [])
                    if r.get("n") == n), {})
        if cur.get("pgid") or "ended" in cur:
            run = cur
            break
        time.sleep(0.1)
    else:
        die(f"run {n} did not start: see logs/pair-run-{n}.driver.log")
    event("pair_run", detail=f"run {n} at {run['commit'][:7]}: "
                             f"{run['command'][:200]}", by="user")
    print(f"{pair_run_line(run)}\n"
          + (f"  killed if {run['log']} is silent for {stall:g} min\n"
             if stall else "  no stall clock (--stall-min=N sets one)\n")
          + "  wait with     python3 .claude/driver/loop.py pair wait\n"
            "  stop it with  python3 .claude/driver/loop.py pair kill")


def pair_supervise(n: int) -> None:
    """The driver's part of a pair run, detached from the session that
    asked for it: launch the command in its own process group, watch the
    stall clock, record how it ended. The one writer of pair-state.json
    while it lives."""
    ps = pair_open()
    run = next(r for r in ps.get("runs") or [] if r.get("n") == n)
    log = ROOT / run["log"]
    stall = run.get("stall_min")
    asked = []
    signal.signal(signal.SIGTERM, lambda *_: asked.append(1))
    how = ""
    with log.open("w") as lf:
        proc = subprocess.Popen(run["command"], shell=True, cwd=ROOT,
                                executable="/bin/bash", stdout=lf,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL,
                                start_new_session=True)
        run.update(sup=os.getpid(), pgid=proc.pid)
        save(pair_file(), ps)
        try:
            while proc.poll() is None:
                time.sleep(PAIR_POLL_S)
                idle = (time.time() - max(last_write(log, []),
                                          run["t0"])) / 60
                if asked:
                    how = "killed: `pair kill`"
                elif stall and idle > stall:
                    how = (f"killed: {run['log']} silent for {idle:.1f} "
                           f"min (--stall-min={stall:g})")
                if how and proc.poll() is None:
                    kill_trial(proc)
        finally:
            if proc.poll() is None:
                kill_trial(proc)
    rc = proc.returncode
    end = {"rc": rc, "minutes": round((time.time() - run["t0"]) / 60, 1),
           "how": how or ("finished, exit code 0" if rc == 0
                          else f"FAILED, exit code {rc}")}
    if run.get("trial"):                                   # preview.15
        # "ended" is written after the score: `pair wait` returns on it
        signal.signal(signal.SIGTERM, _terminated)
        changed = [x for x in sh(f"git diff --name-only {run['commit']} -- . "
                                 f"':!{ruler.SCORES}'").stdout.splitlines()]
        try:
            row = score_out(
                run["out"], run["what"], "trial", run["mark"],
                failed="" if rc == 0 else end["how"], n=run["trial"],
                commit=run["commit"][:7], command=run["command"],
                minutes=end["minutes"], **({"changed": changed[:8]}
                                           if changed else {}))
            end["score"] = ruler.line(row, ruler_cfg())
            end["scores"] = row["scores"]                  # preview.16
            end["rc"] = rc or (1 if row["why"] else 0)
        except KeyboardInterrupt:
            end.update(rc=1, how="killed while it was scored")
        if changed:
            end["changed"] = changed[:8]
    run.update(end, ended=now())
    save(pair_file(), ps)
    event("pair_run_end", detail=pair_run_line(run))


def pair_wait(argv: list) -> None:
    """`loop.py pair wait [--min=N]`: block until the run ends, at most
    nine minutes; exit 1 when it ended badly."""
    mins = next((a.split("=", 1)[1] for a in argv
                 if a.startswith("--min=")), None)
    try:
        mins = PAIR_WAIT_MIN if mins is None else float(mins)
    except ValueError:
        mins = -1
    if not 0 <= mins <= PAIR_WAIT_MIN:
        die(f"--min=<0..{PAIR_WAIT_MIN}>: one call waits at most "
            f"{PAIR_WAIT_MIN} minutes (a Bash call dies at ten); call "
            f"`pair wait` again.")
    until = time.time() + mins * 60
    while True:
        ps = pair_open()
        live = pair_run_live(ps)
        if not live or time.time() >= until:
            break
        time.sleep(min(PAIR_POLL_S, max(0.0, until - time.time())))
    runs = ps.get("runs") or []
    if not runs:
        die("no run was started in this session (`loop.py pair run -- "
            "<command>`).")
    run = runs[-1]
    print(pair_run_line(run))
    if run.get("score"):                                   # preview.15
        print(f"  {run['score']}\n  "
              + " · ".join(f"{k} {v:.4g}" for k, v in
                           (run.get("scores") or {}).items())
              + f"\n  its output: {run.get('out', '')}/\n  {ruler_line()}")
    if run.get("changed"):
        print(f"  !! changed in the tree while it ran: "
              f"{', '.join(run['changed'])} -- if the trial loads one of "
              f"them, run it again")
    if ps.get("explore"):
        print(f"  {explore_left(ps)}")
    log = ROOT / run["log"]
    idle = (time.time() - max(last_write(log, []), run["t0"])) / 60
    if log.exists():
        tail = log.read_text(errors="ignore").splitlines()[-15:]
        print("\n".join(f"  | {l[:300]}" for l in tail)
              or "  | (nothing written yet)")
    if live:
        print(f"STILL RUNNING ({(time.time() - run['t0']) / 60:.1f} min; "
              f"its log was last written {idle:.1f} min ago). `pair wait` "
              f"again, or `pair kill`.")
    elif run.get("rc") != 0:
        sys.exit(1)


def pair_kill() -> None:
    ps = pair_open()
    live = pair_run_live(ps)
    if not live:
        print("no run is going.")
        return
    try:
        os.kill(int(live["sup"]), signal.SIGTERM)
    except (OSError, KeyError, TypeError, ValueError):
        pass
    until = time.time() + KILL_GRACE_SECONDS + 20
    while time.time() < until and pair_run_live(pair_open()):
        time.sleep(0.2)
    run = next(r for r in pair_open().get("runs") or []
               if r.get("n") == live["n"])
    print(pair_run_line(run))
    if "ended" not in run:
        die(f"run {run['n']} is still going after "
            f"{KILL_GRACE_SECONDS + 20} s: `kill -- -{run.get('pgid')}`")


def pair_end(words: str, audit: bool = True) -> None:
    ps = pair_open()
    live = pair_run_live(ps)                               # preview.14
    if live:
        die(f"{pair_run_line(live)}\nIt is still going: `loop.py pair "
            f"wait`, or `loop.py pair kill`, then end the session.")
    ps = pair_open()                 # the supervisor may have written
    runs = ps.get("runs") or []
    dirty = pair_dirty()
    if dirty:
        die("uncommitted work in this tree -- commit it or discard it, "
            "then end the session:\n  " + "\n  ".join(dirty[:20]))
    base = ps["base"]
    head = sh("git rev-parse HEAD").stdout.strip()
    commits = sh(f"git log --oneline {base}..HEAD").stdout.splitlines()
    stamp = re.sub(r"[^0-9]", "", ps["started"])[:14]
    record = f"{stamp[:8]}-{stamp[8:14]}-pair"
    v, built, filed = {}, [], []
    copies = forbidden_copies(base) if forbid_list("forbid_read") else None
    trials = explore_rows(ps)                              # preview.15
    if (commits or trials) and audit:
        evaluator_verdict(ps, pair_audit_prompt(base, commits, words,
                                                 runs, copies)
                          + explore_prompt(ps, trials))
        v = load(VERDICT, {}) or {}
        built = apply_design(v.get("design"), record)
        f = findings_read()
        for line in v.get("findings") or []:
            kind, text = backlog_kind(str(line))
            section = {"fact": "known", "question": "open",
                       "defect": "open"}.get(kind)
            if section and (fid := findings_add(f, section, text, record)):
                filed.append(fid)
        open_ids = {i for i, _ in f["open"]}
        for fid in v.get("resolved") or []:
            if str(fid) in open_ids and findings_move(
                    f, str(fid), f"resolved in {record}"):
                filed.append(f"-{fid}")
        if filed:
            findings_write(f)
        keep_raw(ROOT / "journal" / "raw" / record, ["Evaluation.md"])
        for name in ("Evaluation.md", "verdict.json"):
            (ROOT / name).unlink(missing_ok=True)
    if trials:                                             # preview.15
        void_rows(v.get("void"), trials, record)           # preview.16
        trials = explore_rows(ps)
        f = findings_read()
        mine = explore_findings(f, ps, trials, record)
        if mine:
            findings_write(f)
            filed = mine + filed
    verdict = (str(v.get("verdict") or "no verdict written")
               if (commits or trials) and audit else "not audited ("
               + ("nothing was committed" if not commits and not trials
                  else "--no-audit, the user's choice") + ")")
    design = [l for l in sh(f"git diff {base}..HEAD -- Design.md")
              .stdout.splitlines() if re.match(r"^[+-]\|", l)]
    out = [f"# Session Journal — pair — {ps['started']}", "",
           "_Driver-written at `loop.py pair end`. Only the `## Feedback` "
           "block is the user's to edit._", "",
           "## Request", words.strip() or "(none given)", "",
           "## What changed",
           f"- {len(commits)} commit(s), {base[:7]}..{head[:7]}"]
    out += [f"  - {c}" for c in commits]
    out += ["- Design.md: " + ("unchanged" if not design else "")]
    out += [f"  - `{l}`" for l in design]
    if runs:                                               # preview.14
        out += ["", "## Runs (launched by the driver)"]
        out += [f"- {pair_run_line(r)}" for r in runs]
    if trials:                                             # preview.15
        x = ps.get("explore") or {}
        out += ["", "## Trials (launched, scored and booked by the driver)",
                f"- question: {x.get('question', '(none given)')}"
                + (f" · {x['hours']:g} h given" if x else ""),
                f"- {ruler_line()}"]
        out += [f"- {ruler.line(t, ruler_cfg())} -- {t.get('minutes', '?')} "
                f"min, `{str(t.get('command', ''))[:300]}` at "
                f"{t.get('commit')}" for t in trials]
    out += ["", "## Audit", f"- verdict: {verdict}"]
    if v.get("summary"):
        out.append("- " + " ".join(str(v["summary"]).split())[:400])
    out += [f"  - {' '.join(str(x).split())[:400]}"
            for x in v.get("findings") or []]
    if copies is not None:                                 # preview.14
        out += ["- the driver's comparison with the forbid_read paths: "
                + ("; ".join(copies) or "no added line matched")]
    out += [f"- Design rows shown built: {', '.join(built) or 'none'}",
            f"- filed in Findings.md: {', '.join(filed) or 'nothing'}",
            f"- audit spend: ${ps.get('spent_usd', 0.0):.2f}", "",
            "## Feedback", "(the user's words, or none given)", ""]
    rec = ROOT / "journal" / f"{record}.md"
    rec.parent.mkdir(exist_ok=True)
    rec.write_text("\n".join(out))
    pair_file().unlink()
    # preview.14: bar the goal's draft. `git add -A` took an unreviewed,
    # untracked Goal.md into this commit, whose message did not name it
    # (journal/retro-20261210.md 9.3).
    sha = git_commit(
        f"pair(loop): {' '.join(words.split())[:72] or 'session closed'}\n\n"
        f"{len(commits)} commit(s) {base[:7]}..{head[:7]}; audit: {verdict}"
        + (f" -- {' '.join(str(v.get('summary', '')).split())[:300]}"
           if v.get("summary") else "")
        + f"\nDesign rows built: {', '.join(built) or 'none'}; Findings: "
          f"{', '.join(filed) or 'unchanged'}\nrecord: journal/{record}.md",
        leave=PAIR_UNTRACKED_OK)
    gs = load(GSTATE, {}) or {}
    ex = write_views(read_contract(GOAL_MD) or {}, gs)
    if gs:
        gs["example"] = ex
        save(GSTATE, gs)
    event("pair_end", detail=f"{len(commits)} commit(s); audit {verdict}; "
                             f"record journal/{record}.md", commit=sha)
    print(f"pair session closed: {len(commits)} commit(s), audit {verdict}"
          + (f"\n  {ruler_line()}\n  what won is a lead: a short goal "
             f"confirms it on data no trial was scored on" if trials
             else ""))
    for x in v.get("findings") or []:
        print(f"  - {' '.join(str(x).split())[:300]}")
    print(f"  record        {rec}\n  status page   {ROOT / STATUS_VIEW}"
          + ("\n  the goal resumes with `loop.py start`" if gs else "")
          # preview.14: the record's one part that is the user's stayed
          # an empty template, and nothing asked them for it
          + f"\n  your verdict  write it under `## Feedback` in {rec.name}"
            f" -- what you thought of the session and of each finding "
            f"above; the next [retro] has nothing else of yours")


def phase_pair(args: list, argv: list, tail=None) -> None:
    sub = args[1] if len(args) > 1 else ""
    if sub == "start":
        pair_start(" ".join(args[2:]), argv)
    elif sub == "end":
        pair_end(" ".join(args[2:]), audit="--no-audit" not in argv)
    elif sub == "run":                                      # preview.14
        # one token after `--` is a shell line; several are its words
        pair_run(" ".join(args[2:]) if tail is None else tail[0]
                 if len(tail) == 1 else shlex.join(tail).replace(
                     "'{out}'", "{out}"), argv,
                 "" if tail is None else " ".join(args[2:]))
    elif sub == "wait":
        pair_wait(argv)
    elif sub == "kill":
        pair_kill()
    elif sub == "_supervise":
        pair_supervise(int(args[2]))
    else:
        die('usage: loop.py pair start [--explore "<question>" --hours=N] | '
            'pair run [--try "<what is different>" [--as=simplest]] '
            '[--stall-min=N] -- <command> | pair wait [--min=N] | pair kill '
            '| pair end "<what was decided, in the user\'s words>" '
            '[--no-audit]')


def phase_findings(args: list, source: str = "discussion") -> None:
    """`loop.py findings` prints what is new since the last sign-off (the
    front discussion opens with it); `loop.py findings add open "<text>"`
    records an unknown the discussion raised, in the driver's format;
    `loop.py findings init` writes an empty one ([init])."""
    if len(args) >= 2 and args[1] == "init":         # [init] opens a project
        if FINDINGS.exists():
            print("Findings.md already exists; nothing written")
        else:
            findings_write(findings_read())
            print("wrote an empty Findings.md")
        return
    if len(args) >= 4 and args[1] == "add" and args[2] in (
            "known", "ruled_out", "open"):
        f = findings_read()
        fid = findings_add(f, args[2], " ".join(args[3:]), source)
        findings_write(f)
        print(f"added {fid}" if fid else "already there; nothing added")
        whole = ROOT / FINDINGS_WHOLE / f"{fid}.md"
        if fid and whole.exists():
            print(f"  it is over {FINDING_MAX} characters: Findings.md shows "
                  f"its beginning and {FINDINGS_WHOLE}/{fid}.md holds all of "
                  f"it. Commit both. (Put the result first: the beginning "
                  f"is what every session reads.)")
        return
    f = findings_read()
    since = f.get("reviewed", "")
    print(f"Findings.md -- new since the last sign-off ({since or 'never'}):")
    n = 0
    for k, title, _ in FINDINGS_SECTIONS:
        for i, rest in f[k]:
            m = re.search(r"(\d{4}-\d{2}-\d{2})", rest)
            if not since or (m and m.group(1) > since):
                print(f"  [{title}] {i} {rest}")
                n += 1
    if not n:
        print("  (nothing)")


def main() -> None:
    # v8.1.1: through `tee`, stdout is block-buffered at 8 KB. A 54
    # minute run left logs/driver.log at ZERO bytes and the
    # `== HUMAN GATE ==` banner never appeared -- the documented way to
    # follow a loop could not announce the one thing needing a human.
    sys.stdout.reconfigure(line_buffering=True)
    signal.signal(signal.SIGTERM, _terminated)             # preview.4
    argv = sys.argv[1:]
    global DIE_HEAD
    # preview.14: everything after a bare `--` is a pair run's command.
    tail = None
    if "--" in argv:
        argv, tail = argv[:argv.index("--")], argv[argv.index("--") + 1:]
    # preview.14: every `-` argument used to be dropped unread, so
    # `loop.py init --help` ran init and wrote .claude/cdd.json, and
    # `loop.py --help` went on to start a driver
    # (journal/retro-20261210.md 9.4).
    if "-h" in argv or "--help" in argv:
        print(USAGE)
        return
    unknown = [a for a in argv if a.startswith("-") and a != "-"
               and a.split("=", 1)[0] not in FLAGS]
    if unknown:
        DIE_HEAD = "loop.py: REFUSED"
        die(f"unknown option {', '.join(unknown)}. `loop.py --help` lists "
            f"the commands and their options. (Text that begins with `-` "
            f"reads as an option: start it with another character.)")
    allow_here = "--here" in argv
    cmd = next((a for a in argv if not a.startswith("-")), "")
    if cmd in ("status", "stop", "note", "pause-after", "manifest", "init",
               "signoff", "findings", "review-goal", "approve", "reject",
               "view", "pair", "next", "end-experiment", "ruler"):
        DIE_HEAD = f"loop.py {cmd}: REFUSED"
    args = [a for a in argv if not a.startswith("-")]

    if args and args[0] in ("status", "stop", "note", "pause-after",
                            "signoff", "findings", "approve", "reject",
                            "view", "next", "end-experiment", "ruler"):
        elsewhere = find_loop()
        if elsewhere != ROOT:
            print(f"(the goal is in {elsewhere})")
            rebind(elsewhere)

    if args and args[0] == "pause-after":
        # v8.1.19: stop after the named ticket of the running experiment
        # PASSES and its commit lands; `start` resumes. The one way to
        # stop the chain cleanly before its end (Mark: "隨時插手喊停").
        tid = " ".join(args[1:]).strip()
        if not tid:
            die('usage: loop.py pause-after "Phase N, Step M"')
        st = load(STATE, None)
        if not isinstance(st, dict):
            die("no experiment is running here -- nothing to pause")
        plan = ROOT / "Plan.md"
        known = list(tickets(plan.read_text())) if plan.exists() else []
        ids = [i for i, *_ in known]
        if ids and tid not in ids:
            die(f"'{tid}' is not a ticket in Plan.md. Tickets: "
                + ", ".join(ids))
        APPROVALS.mkdir(exist_ok=True)
        pause_flag().write_text(tid + "\n")
        event("pause_requested", detail=f"pause after {tid}", by="user")
        print(f"the driver will pause after {tid} PASSES and is committed; "
              f"`start` resumes.")
        return
    if args and args[0] == "next":                          # preview.12
        phase_next(args, argv)
        return
    if args and args[0] == "end-experiment":                # preview.12
        why = " ".join(args[1:]).strip()
        if not why:
            die('usage: loop.py end-experiment "<why>"')
        if not STATE.exists():
            die("no experiment is in flight here -- nothing to end")
        APPROVALS.mkdir(exist_ok=True)
        end_flag().write_text(why + "\n")
        event("end_requested", detail=why, by="user")
        print("the experiment ends at the next safe point: a running trial "
              "is stopped within a minute (SIGTERM, then its grace), a "
              "running session finishes first. Its close-out files what it "
              "had"
              + ("." if driver_running(ROOT) else
                 "; no driver is running here, so that is when `loop.py "
                 "start` resumes."))
        return
    if args and args[0] == "note":
        text = " ".join(args[1:]).strip()
        if not text:
            die('usage: loop.py note "<what you changed and why>"')
        event("note", detail=text, by="user")
        print("noted in events.jsonl")
        return
    if args and args[0] == "status":
        if "--json" in argv:
            print(json.dumps({"goal": load(GSTATE, {}),
                              "experiment": load(STATE, {})}, indent=2))
        else:
            phase_status(experiment_cfg())
        return
    if args and args[0] == "stop":                          # preview.4
        phase_stop()
        return
    if args and args[0] == "view":                          # preview.9
        phase_view()
        return
    if args and args[0] == "ruler":                         # preview.15
        phase_ruler(args, argv, tail)
        return
    if args and args[0] == "pair":                          # preview.10
        phase_pair(args, argv, tail)
        return
    if args and args[0] == "signoff":
        phase_signoff(args)
        return
    if args and args[0] in ("approve", "reject"):           # preview.2
        phase_human(args)
        return
    if args and args[0] == "review-goal":                   # preview.2
        phase_review_goal(argv)
        return
    if args and args[0] == "findings":
        src = "discussion"
        if "--source" in argv:                 # [init]: the record it came from
            i = argv.index("--source")
            src = argv[i + 1] if i + 1 < len(argv) else src
            args = [a for a in args if a != src]
        phase_findings(args, src)
        return
    if args and args[0] == "init":              # 8.3.0
        phase_init(argv)
        return
    if args and args[0] == "manifest":
        p = write_manifest()
        m = load(p, {})
        print(f"wrote {p.relative_to(ROOT)}: version {m.get('version')}, "
              f"{len(m.get('files', {}))} template files")
        return

    g = read_contract(GOAL_MD)
    if g is None:
        die(contract_error(GOAL_MD) + " -- the [loop] Ask phase writes it "
            "with you (a one-line goal, budgets, models, and a `## Contract` "
            "json block).")
    bad = goal_problems(g)
    if bad:
        die("Goal.md's Contract is not usable:\n  - " + "\n  - ".join(bad))
    bad = design_problems()                                 # preview.9
    if bad:
        die("Design.md is not usable:\n  - " + "\n  - ".join(bad))
    machinery()
    g["budgets"] = {**(project_cfg().get("budgets") or {}), **g["budgets"]}

    if pair_held() and (not args or args[0] == "start"):     # preview.10
        die(pair_held())
    if args and args[0] == "start":
        gs0 = load(GSTATE, None)
        if isinstance(gs0, dict) and gs0.get("phase") == "redirected":
            why = redirect_problem(gs0)                      # preview.7
            if why:
                die(why)
        if not in_linked_worktree() and not GSTATE.exists():
            why = signoff_leftovers(g)                       # preview.7
            if why:
                die(why)
        if not GSTATE.exists() and not unfinished_here():   # preview.2
            big = goal_size_problems(g) + moves_problems(g)  # preview.12
            if big:
                die("Goal.md's Contract is not usable:\n  - "
                    + "\n  - ".join(big))
            why = goal_review_problem()
            if why:
                die(why)
        # preview.7: a goal now also stops for a confirmed redirect, and
        # nothing else tells the user (twaiOcrV2 had no notify.sh in either
        # tree). Watching `status` yourself is a choice you state.
        if notify_gap() and "--no-push" not in argv:
            die(notify_gap() + ".\n  Or `loop.py start --no-push` to "
                "watch `loop.py status` yourself.")
        phase_start(g, allow_here)
        return
    if args and args[0] == "check":
        print("  goal: " + str(g.get("goal")))
        print("  isolation: "
              + ("linked worktree" if in_linked_worktree()
                 else "primary tree -- `start` will make a worktree"))
        if EXPERIMENT.exists():
            validate_goal(experiment_cfg())
            print("  experiment contract: usable")
        gap = notify_gap()
        if gap:
            print(f"!! {gap}")
        left = "" if in_linked_worktree() else signoff_leftovers(g)
        if left:
            print(f"!! {left}")
        return

    require_isolation(g, allow_here)
    hold_driver_lock()                         # 8.3.3
    if not GSTATE.exists():                    # preview.2: what it RUNS
        why = goal_review_problem()
        if why:
            die("the Goal.md this driver would run is not the reviewed "
                "one: " + why)
    ensure_gitignore()
    gs = load_gstate(g)
    clock_start(gs)
    event("goal_start" if not gs["experiments"] and gs["phase"]
          == "strategize" else "goal_resume", detail=g.get("goal", ""))
    try:
        run_goal(g, gs)
    finally:
        clock_stop(gs)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt as e:          # Ctrl-C, or `loop.py stop`
        print(f"[{now()}] driver stopped ({e or 'interrupt'}); every cleanup "
              f"ran. `loop.py start` resumes.", flush=True)
        sys.exit(130)
