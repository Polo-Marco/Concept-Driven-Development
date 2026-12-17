"""The project's ruler (8.4.0-preview.15): one command that scores an
output directory, the rows it has given, and what a new one means.

journal/retro-20261217-twaiocrv2.md, problems 1 and 2. Six goals and
$1,751 carried 155 bars, one of them about how good the output was; the
project had no ruler until day ten, and the way that won by 2.5 times --
the whole page to one model, untuned -- was first measured on day
fourteen, outside the loop, in two hours. So: the ruler first, with the
simplest way's number on it, and every later number beside that one.

The ruler is the user's, in `.claude/cdd.json`:

    "ruler": {"command": "python3 scripts/score.py {out}",
              "main": "label_acc", "better": "higher", "noise": 0.01,
              "files": ["data/dev.json"]}

The driver runs it; no session writes `journal/scores.jsonl`. Everything
here takes the project root and returns data; loop.py prints and records.
"""
import hashlib
import json
import math
import re
import shlex
import subprocess
from pathlib import Path

KEYS = ("command", "main", "better", "noise", "files")
SCORES = "journal/scores.jsonl"
LOG = "logs/ruler.log"
TRIALS = "trials"           # trials/<n>/, what a trial wrote; gitignored
TIMEOUT_S = 7200
MARKS = ("simplest", "ceiling")
EXAMPLE = ('{"command": "python3 scripts/score.py {out}", "main": '
           '"<the number that decides>", "noise": <the largest difference '
           'that is not one>}')


def number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


def problems(r) -> list:
    """What is wrong with a `ruler` object."""
    if not isinstance(r, dict):
        return [f"ruler: an object, e.g. {EXAMPLE}"]
    out = [f"ruler: unknown key '{k}' (keys: {', '.join(KEYS)})"
           for k in r if k not in KEYS]
    if "{out}" not in str(r.get("command", "")):
        out.append("ruler.command: a command holding {out}, the directory "
                   "it scores; it prints one JSON object of numbers")
    if not str(r.get("main") or "").strip():
        out.append("ruler.main: the number that decides, by its key")
    if r.get("better", "higher") not in ("higher", "lower"):
        out.append('ruler.better: "higher" or "lower"')
    if not number(r.get("noise")) or r["noise"] < 0:
        out.append("ruler.noise: a number >= 0 -- how far two scores of the "
                   "same thing lie apart; measure it")
    f = r.get("files", [])
    if not isinstance(f, list) or not all(isinstance(x, str) for x in f):
        out.append("ruler.files: a list of paths (the reference, the sample "
                   "list), or leave it out")
    return out


def files(r: dict, root: Path) -> list:
    """What the ruler is made of: every file its command names, and the
    ones listed."""
    try:
        words = shlex.split(r["command"])
    except ValueError:
        words = r["command"].split()
    return sorted({p for p in words + list(r.get("files") or [])
                   if "{out}" not in p and (root / p).is_file()})


def key(r: dict, root: Path) -> str:
    """Two scores compare only under the same key: the same command,
    number and direction, and the same bytes in its files."""
    h = hashlib.sha256(json.dumps(
        [r["command"], r["main"], r.get("better", "higher")]).encode())
    for p in files(r, root):
        h.update(p.encode() + b"\0" + (root / p).read_bytes())
    return h.hexdigest()[:12]


def run(r: dict, out: str, root: Path) -> tuple:
    """(the numbers it printed, "") or ({}, why not)."""
    cmd = r["command"].replace("{out}", shlex.quote(str(out)))
    log = root / LOG
    log.parent.mkdir(exist_ok=True)
    try:
        p = subprocess.run(cmd, shell=True, executable="/bin/bash", cwd=root,
                           text=True, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {}, f"the ruler ran past {TIMEOUT_S / 3600:g} h"
    log.write_text(f"$ {cmd}\n{p.stdout}\n{p.stderr}")
    if p.returncode:
        tail = " ".join(p.stderr.split())[-300:]
        return {}, f"the ruler exited {p.returncode} ({LOG}) {tail}".strip()
    got = None
    for text in [p.stdout] + p.stdout.splitlines()[::-1]:
        try:
            got = json.loads(text)
        except ValueError:
            continue
        if isinstance(got, dict):
            break
    if not isinstance(got, dict):
        return {}, f"the ruler printed no JSON object ({LOG})"
    nums = {k: v for k, v in got.items() if number(v)}
    if r["main"] not in nums:
        return {}, f"the ruler printed no number `{r['main']}` ({LOG})"
    return nums, ""


def rows(root: Path) -> list:
    """Every row of the scoreboard. One an audit took off (`void`, a line
    of its own: the file is only ever added to) has no number any more."""
    try:
        text = (root / SCORES).read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    void = {d["void"]: str(d.get("why", "")) for d in out if "void" in d}
    return [{**d, "value": None, "scores": {}, "verdict": "void",
             "why": void[d["n"]]} if d.get("n") in void else d
            for d in out if "void" not in d]


def board(r: dict, root: Path) -> dict:
    """The rows that compare with each other now, and the ones that
    matter: the simplest way, the best so far, the ceiling. Each verdict
    is read off the numbers again, so a row taken off stops being what
    the later ones were worse than."""
    k = key(r, root)
    mine = [dict(x) for x in rows(root) if x.get("ruler") == k]
    scored = [x for x in mine if number(x.get("value"))]
    sign = -1 if r.get("better") == "lower" else 1
    top = None
    for x in scored:
        x["verdict"] = verdict(x["value"], top, r)
        if x.get("mark") != "ceiling" and (
                top is None or sign * (x["value"] - top["value"]) > 0):
            top = x

    def last(mark):
        return next((x for x in reversed(scored) if x.get("mark") == mark),
                    None)
    return {"key": k, "rows": mine, "simplest": last("simplest"),
            "ceiling": last("ceiling"),
            "best": top}


def verdict(value, best, r: dict) -> str:
    """better | same | worse than the best so far, past the noise."""
    if best is None:
        return "first"
    d = (value - best["value"]) * (-1 if r.get("better") == "lower" else 1)
    return "better" if d > r["noise"] else "worse" if d < -r["noise"] \
        else "same"


def next_n(root: Path) -> int:
    """The next row's number: past every row and every trial's directory."""
    kept = [int(d.name) for d in (root / TRIALS).glob("[0-9]*")
            if d.name.isdigit()]
    return 1 + max(kept + [x["n"] for x in rows(root)
                           if isinstance(x.get("n"), int)], default=0)


def add(row: dict, root: Path) -> dict:
    """Append one line: a row, numbered across the project, or the
    `void` of one."""
    if "void" not in row:
        row = {"n": row.get("n") or next_n(root), **row}
    p = root / SCORES
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def line(row: dict, r: dict) -> str:
    """One row, as a person reads it."""
    v = row.get("value")
    return (f"#{row.get('n', '?')} {r['main']} "
            + (f"{v:.4g}" if number(v) else "no score")
            + f" -- {row.get('verdict', '?')}"
            + (f" ({row['mark']})" if row.get("mark") else "")
            + f": {row.get('what', '')}"
            + (f" [{row['why']}]" if row.get("why") else ""))


def summary(r: dict, root: Path) -> str:
    """Simplest, best and ceiling on one line."""
    b = board(r, root)

    def one(k):
        x = b[k]
        if not x:
            return f"no {k} scored yet"
        what = x["what"] if len(x["what"]) <= 60 else x["what"][:59] + "…"
        return f"{k} {x['value']:.4g} (#{x['n']} {what})"
    return (f"{r['main']} ({r.get('better', 'higher')} is better, noise "
            f"{r['noise']:g}): " + " · ".join(
                [one("simplest"), one("best")]
                + ([one("ceiling")] if b["ceiling"] else [])))


def unkept_scripts(command: str, root: Path) -> list:
    """The scripts a command names that git does not keep. A trial is a
    command AT a commit: one project's trials ran from a gitignored
    directory, one was edited while it ran, and its settings could not
    be shown afterwards (the same retro, problem 4)."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    out = []
    for w in dict.fromkeys(words):
        p = root / w
        if not re.search(r"\.(?:py|sh|js|ts|rb|pl|R|jl)$", w) \
                or not p.is_file():
            continue
        got = subprocess.run(["git", "ls-files", "--error-unmatch", "--", w],
                             cwd=root, capture_output=True)
        if got.returncode:
            out.append(w)
    return out
