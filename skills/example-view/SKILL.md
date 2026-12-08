---
name: example-view
description: The owner's example. How a project builds and keeps `scripts/example.sh` (one input going through the system end to end) and the page it writes, `views/example.html`. The Planner reads it when a ticket creates or changes a stage; the Generator loads it for that ticket.
author: framework
version: 8.4.0-preview.9
---

# The owner's example — `scripts/example.sh` and `views/example.html`

## Purpose

The owner cannot read the code, the plan or four core documents to
learn what the system does. They can look at ONE real input and see
what every stage did to it. That is the example. The same run is the
project's cheapest dry run and its plainest regression check: when a
change moves what happens to the example, the page shows where.

The driver runs it at every experiment's close-out and whenever the
owner types `python3 .claude/driver/loop.py view`. A missing or failing
example is told to the next Strategist.

## 1. The contract (driver-checked)

- **`scripts/example.sh`**, run from the project root with `bash`,
  exits 0 and writes **`views/example.html`** during that run. A page
  left by an earlier run does not count.
- It finishes inside the limit: 600 s, or `example_timeout_s` in
  `.claude/cdd.json`. Past it the driver kills the whole process group.
- Its output goes to `logs/example.log`.

Everything else is the project's choice.

## 2. What the example is

- **One representative input, end to end.** A page through an OCR
  pipeline; a request through a service; a user task through a UI; a
  batch through a training step and its evaluation. One — two when a
  second shows a branch the first cannot.
- **On data every role may read.** Public or synthetic. Never a path
  `Goal.md` lists under `forbid_read`: the page lands where sessions
  read it. The owner may run the same script on private data
  themselves; no session does.
- **Every stage leaves a record** of what it received, what it
  produced and what it decided, in a work directory that is gitignored
  with an ANCHORED line (`/example/`, or the project's data root): a
  bare `example/` also ignores `tests/fixtures/example/`. The stage writes the
  record; the page does not re-derive it.
- **A stage that costs a model or a GPU is replayed, not re-run.** The
  script keeps the stage's stored output for the example input and
  re-runs only the cheap stages after it; it re-runs the costly stage
  when that stage's code or configuration changed (compare a hash the
  record carries). State in the page which stages were replayed.
- **A user interface is exercised as its user would**: a scripted
  session in a headless browser, one screenshot per step, with the
  state behind it. A screenshot nobody took proves nothing about the
  screen.

## 3. The page

`views/example.html` is built by a committed script from the stage
records: a template and the data, nothing typed by hand.

- **Self-contained.** No network: styles and scripts inline, images as
  `data:` URIs, sized down (a page image at about 800 px wide). A few
  megabytes at most.
- **It shows, in order:** the input; what each stage did to it, drawn
  ON the input where the stage works on regions (boxes on a page,
  highlights in a text, a screenshot per step); where stages or
  sources disagree and what was done about it; the outcome of every
  unit, as a legend with counts; what reaches the person.
- **Every number and label comes from a record.** No sentence the
  records do not carry; a stage with no record is shown as "no record",
  never left out.
- **The same records give the same page.** No timestamps or random ids
  in the body except the "built at" line.
- **Readable in light and dark**, and at phone width.

## 4. Tickets

- The first experiment that builds a system builds its thinnest end to
  end path and the example with it — before any stage is made good.
- A ticket that adds, removes or changes a stage updates the stage's
  record, `scripts/example.sh` and the page builder in the SAME
  ticket; its Boundary names them and its Run Command runs the example.
- The page builder has a test on a small committed fixture record
  (never on live output): it builds, and a record with a missing stage
  builds a page that says so.
- `views/` is gitignored (the driver ensures it). The work directory
  is gitignored, anchored, by the ticket that creates it.

## Rules

DO:
- Keep the example running: a red example is a regression.
- Replay costly stages from their stored output.
- Show disagreement and what is handed to the person.

DO NOT:
- Read a `forbid_read` path, or copy private content into the page.
- Hand-write the page, or fetch anything when it opens.
- Let the example write a criterion's `source`.

## Self-check

- Does `bash scripts/example.sh` exit 0 from a clean checkout plus the
  stored stage outputs, inside the limit?
- Is every stage of the system on the page, with its record?
- Would the owner see, on this page, the defect an audit of the code
  would miss?
