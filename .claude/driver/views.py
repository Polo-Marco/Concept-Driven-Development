"""The owner's status page (8.4.0-preview.9): data in, HTML out.

The driver gathers the data (loop.status_view_data) and writes the file;
nothing here reads the disk, so the page is the same for the same data.
The example page beside it (`views/example.html`) is the project's own:
`scripts/example.sh` writes it.
"""
import html

CSS = """
:root{--bg:#f6f7f9;--fg:#1c2330;--mut:#5d6776;--line:#d8dde6;--card:#fff;
--ok:#17803d;--wait:#b25408;--off:#667085;--bad:#b42318}
@media (prefers-color-scheme: dark){:root{--bg:#12161d;--fg:#e6eaf0;
--mut:#9aa5b4;--line:#2d3644;--card:#1a2029;--ok:#55d28e;--wait:#ffb35a;
--off:#a2abb8;--bad:#ff8a80;color-scheme:dark}}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.6 system-ui,"Noto Sans TC","PingFang TC",sans-serif}
main{max-width:980px;margin:0 auto;padding:28px 16px 56px;display:flex;
flex-direction:column;gap:28px}
h1{font-size:26px;margin:0;line-height:1.3}
h2{font-size:18px;margin:0 0 10px}
p{margin:0}.mut{color:var(--mut);font-size:13px}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);
border-radius:6px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;vertical-align:top;padding:8px 12px;
border-bottom:1px solid var(--line)}
th{font-size:12px;letter-spacing:.05em;color:var(--mut);font-weight:600}
tr:last-child td{border-bottom:0}
.pill{font-size:12px;font-weight:700;white-space:nowrap}
.ok{color:var(--ok)}.wait{color:var(--wait)}.off{color:var(--off)}
.bad{color:var(--bad)}
.facts{display:flex;flex-wrap:wrap;gap:8px 28px}
.facts b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
.you{border-left:4px solid var(--wait);padding:6px 12px;background:var(--card)}
ul{margin:0;padding-left:1.2em}a{color:inherit}
"""

DESIGN_PILL = {"built": ("ok", "built"),
               "decided": ("wait", "decided, not built yet"),
               "open": ("off", "open"), "deferred": ("off", "deferred")}
EXAMPLE_PILL = {"ok": ("ok", "ran"), "failed": ("bad", "failed"),
                "missing": ("wait", "no example yet"),
                "skipped": ("off", "not run now")}


def e(text) -> str:
    return html.escape(str(text if text is not None else ""))


def table(head: list, rows: list) -> str:
    if not rows:
        return '<p class="mut">Nothing yet.</p>'
    return ('<div class="wrap"><table><thead><tr>'
            + "".join(f"<th>{e(h)}</th>" for h in head)
            + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>"
                      for r in rows)
            + "</tbody></table></div>")


def pill(kind: str, label: str) -> str:
    return f'<span class="pill {kind}">{e(label)}</span>'


VERDICT_PILL = {"better": "ok", "worse": "bad", "failed": "bad"}


def number_html(r: dict) -> str:
    """The first thing on the page (preview.15): what the goal moves and
    how good the output is, beside the simplest way."""
    out = ["<section><h2>The number</h2>"]
    if r.get("moves"):
        out.append(f'<p class="you">{e(r["moves"])}</p>')
    if not r.get("set"):
        return "".join(out) + f'<p class="wait">{e(r["line"])}</p></section>'
    out.append('<div class="facts">' + "".join(
        f'<div><b>{v:.4g}</b><span class="mut">{e(k)}: {e(what[:80])}'
        f"</span></div>" for k, v, what in r["marks"])
        + f'</div><p class="mut">{e(r["line"].split(": ")[0])}'
        + (". A trial is scored on the ruler's own data, which it was "
           "chosen on: a goal on data no trial saw confirms it."
           if any(x.get("by") == "trial" for x in r["rows"]) else "")
        + "</p>")
    out.append(table(["#", "What was tried", r["main"], ""], [
        [e(x.get("n")), e(x.get("what")) + (
            f' <span class="mut">{e(x["why"])}</span>' if x.get("why")
            else ""),
         f'{x["value"]:.4g}' if isinstance(x.get("value"), (int, float))
         else "–",
         pill(VERDICT_PILL.get(x.get("verdict"), "off"),
              x.get("mark") or x.get("verdict", ""))] for x in r["rows"]]))
    return "".join(out) + "</section>"


def status_html(d: dict) -> str:
    """One page: the number, where the goal stands, the design and what
    of it is built, the example, the experiments, what Findings holds."""
    goal = d.get("goal") or {}
    out = [f"<h1>{e(d.get('title') or 'Status')}</h1>",
           f'<p class="mut">{e(d.get("framework", ""))} · written '
           f'{e(d.get("generated", ""))} by the driver; do not edit.</p>']
    if d.get("ruler"):
        out.append(number_html(d["ruler"]))
    if goal:
        out.append(
            '<section><h2>Where the goal stands</h2><div class="facts">'
            + "".join(f"<div><b>{e(v)}</b><span class=\"mut\">{e(k)}</span>"
                      "</div>" for k, v in goal.get("facts", []))
            + "</div>"
            + (f'<p class="you">{e(goal["waiting"])}</p>'
               if goal.get("waiting") else "")
            + ("<p>Next, set by you: " + "; then ".join(
                e(q) for q in d["queue"]) + "</p>" if d.get("queue") else "")
            + "</section>")

    rows = []
    for r in d.get("design") or []:
        state = "built" if r.get("built") else r.get("status", "open")
        kind, label = DESIGN_PILL.get(state, ("off", state))
        why = e(r.get("why", ""))
        if r.get("built"):
            why += (f'<br><span class="mut">built: '
                    f'{e(r["built"].get("evidence", ""))} '
                    f'({e(r["built"].get("record", ""))})</span>')
        rows.append([e(r.get("component", "")), e(r.get("now", "")), why,
                     pill(kind, label)])
    out.append("<section><h2>Design</h2>"
               + "".join(f'<p class="bad">{e(p)}</p>'
                         for p in d.get("design_problems") or [])
               + (table(["Component", "Now", "Why", "Status"], rows)
                  if rows or not d.get("design_missing") else
                  '<p class="mut">No Design.md here: the owner\'s decided '
                  'design goes there, one row per component.</p>')
               + "</section>")

    ex = d.get("example") or {}
    kind, label = EXAMPLE_PILL.get(ex.get("status"), ("off", "unknown"))
    out.append(
        "<section><h2>The example</h2><p>" + pill(kind, label) + " "
        + (f'<a href="{e(ex.get("href", "example.html"))}">one input, '
           f"end to end</a> " if ex.get("page") else "")
        + f'<span class="mut">{e(ex.get("detail", ""))}</span></p></section>')

    def showed(x):          # preview.13: a run names what to open first
        return e(x.get("summary") or x.get("reason") or "") + "".join(
            f'<br><span class="mut">open first:</span> '
            f'<a href="../{e(i.get("path"))}">{e(i.get("path"))}</a> '
            f'<span class="mut">{e(i.get("why"))}</span>'
            for i in x.get("inspect") or [])

    def whose(x):
        return ("yours" if x.get("kind") in ("change", "run")
                or x.get("from_owner") else "")

    out.append("<section><h2>Experiments</h2>" + table(
        ["#", "Experiment", "Outcome", "What it showed"],
        [[e(x.get("n")), e(x.get("title"))
          + (" " + pill("off", whose(x)) if whose(x) else ""),
          e(x.get("outcome")), showed(x)]
         for x in d.get("experiments") or []]) + "</section>")

    f = d.get("findings") or {}
    out.append(
        "<section><h2>Findings</h2><p class=\"mut\">"
        + " · ".join(f"{e(k)} {e(v)}" for k, v in f.get("counts", []))
        + "</p>" + table(["Id", "Latest entries"],
                         [[e(i), e(t)] for i, t in f.get("recent", [])])
        + "</section>")
    return ("<!doctype html><html><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            f"initial-scale=1\"><title>{e(d.get('title') or 'Status')}"
            f"</title><style>{CSS}</style></head><body><main>"
            + "".join(out) + "</main></body></html>\n")
