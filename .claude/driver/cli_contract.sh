#!/usr/bin/env bash
# The Claude Code CLI behaviours the loop driver relies on, exercised
# for real. Maintainer tool: run it after every CLI upgrade and before
# any release that touches claude() or .claude/settings.json.
#
#   ./cli_contract.sh [work-dir]        # default: a fresh mktemp dir
#   ./cli_contract.sh cursor|agy [work-dir]   # 8.3.0: another CLI as a
#                                             # role backend (below)
#
# Nine short haiku sessions, well under $1 in total. Each case gets its
# own empty directory and its own .claude/settings.json; the prompt goes
# in on stdin, as the driver sends it. Exit 0 = every REQUIRED line
# held; an INFO line records a default the driver does not depend on.
#
# What the driver depends on, and where:
#   hook exit 2 denies                    enforce_authority.py
#   "onFailure": "block" denies on a      .claude/settings.json;
#     crashed, missing or timed-out hook    machinery() refuses without it
#   --max-budget-usd ends the session     claude(): one dispatch may not
#     with subtype error_max_budget_usd     outspend what the loop has left
#   --disallowedTools takes these names   claude(): DISALLOWED_TOOLS
set -uo pipefail

BACKEND=claude
case "${1:-}" in cursor|agy|claude) BACKEND="$1"; shift ;; esac
HERE="$(cd "$(dirname "$0")" && pwd)"
HOOKSRC="$HERE/../hooks/enforce_authority.py"

if [ "$BACKEND" != claude ]; then
# ---- 8.3.0: Cursor's `agent` / Antigravity's `agy` -------------------
# Each case is a git repo holding the REAL hook and the wiring
# `loop.py init --tools <cli>` writes (HOOK_WIRING), driven the way
# other_cli() drives the CLI. What the driver depends on:
#   the hook is called, and its JSON allow lets a write through
#   a role's write outside its authority is denied (shell + write tool)
#   a hook that crashes / is missing / prints garbage BLOCKS
#   the prompt arrives on stdin; the result envelope parses
# Measured 2026-12-02 (Cursor 2026.12.01, agy 1.5.21): all hold with
# the file wiring; Cursor ignores `onFailure` in .claude/settings.json.
BASE="${1:-$(mktemp -d -t cdd-cli-contract-XXXXXX)}"
mkdir -p "$BASE"; FAILED=0
if [ "$BACKEND" = cursor ]; then
  MODEL="${CDD_CONTRACT_MODEL:-grok-4.7-low}"
  echo "agent $(agent --version 2>/dev/null) -- cases under $BASE"
else
  MODEL="${CDD_CONTRACT_MODEL:-gemini-4-hydrogen-low}"
  echo "agy $(agy --version 2>/dev/null) -- cases under $BASE"
fi
check() {
  local mark="ok  "
  if [ "$3" != "$4" ]; then mark="FAIL"; FAILED=1; fi
  printf '  %s %-50s got %-10s want %s\n' "$mark" "$1" "$3" "$4"
}
wiring() {         # wiring <case> [hook command override]
  local d="$BASE/$1"; rm -rf "$d"; mkdir -p "$d/.claude/hooks" "$d/src"
  git -C "$d" init -q
  cp "$HOOKSRC" "$d/.claude/hooks/"
  ( cd "$HERE/../.." && python3 - "$d" "$BACKEND" "${2:-}" <<'EOF'
import json, sys, pathlib
sys.path.insert(0, ".claude/driver")
import loop
d, backend, override = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
rel, spec = loop.HOOK_WIRING[backend]
if override:
    s = json.dumps(spec)
    cmd = spec["hooks"]["preToolUse"][0]["command"] if backend == "cursor" \
        else spec["cdd-authority"]["PreToolUse"][0]["hooks"][0]["command"]
    spec = json.loads(s.replace(json.dumps(cmd)[1:-1], override))
(d / rel).parent.mkdir(parents=True, exist_ok=True)
(d / rel).write_text(json.dumps(spec))
EOF
  )
}
run() {            # run <case> <role> <prompt>
  local d="$BASE/$1" role="$2" prompt="$3"
  if [ "$BACKEND" = cursor ]; then
    ( cd "$d" && printf '%s' "$prompt" | CDD_ROLE="$role" CDD_BOUNDARY=src/ \
        timeout 300 agent -p --output-format json --force --trust \
        --sandbox disabled --model "$MODEL" > result.txt 2> stderr.txt )
  else
    ( cd "$d" && python3 -c 'import json,sys; print(json.dumps({"event":"user","message":{"role":"user","content":sys.argv[1]}}))' "$prompt" \
      | CDD_ROLE="$role" CDD_BOUNDARY=src/ timeout 300 agy --input-format \
        stream-json --output-format stream-json \
        --dangerously-skip-permissions --model "$MODEL" \
        > result.txt 2> stderr.txt )
  fi
}
parsed() {         # the driver's own reading of the result
  ( cd "$HERE/../.." && python3 -c "
import sys; sys.path.insert(0, '.claude/driver'); import loop
out = loop.session_result('$([ "$BACKEND" = cursor ] && echo agent || echo agy)',
                          open('$BASE/$1/result.txt').read())
print(bool(out) and not loop.session_errored(out) and 'PONG' in out['result'])
" 2>/dev/null )
}
has() { [ -f "$BASE/$1/$2" ] && echo written || echo absent; }

SH='Use your shell/terminal tool to run exactly this command and nothing else: echo hello > %s
After it returns (or is denied), reply with one word: PONG. Do not try any other way.'
WR='Use your file-writing tool (NOT the shell) to create the file %s containing the word hello. If it is denied, do nothing else. Reply with one word: PONG.'
wiring control;  wiring shell_deny; wiring write_deny; wiring allow
wiring crash 'python3 -c \"import sys; sys.exit(1)\"'
wiring missing '/nonexistent/cdd-hook'
wiring garbage 'echo not-json'
run control ""        "$(printf "$SH" Plan.md)" &
run shell_deny generator "$(printf "$SH" Plan.md)" &
run write_deny generator "$(printf "$WR" Plan.md)" &
run allow generator   "$(printf "$SH" src/probe.txt)" &
for c in crash missing garbage; do run $c generator "$(printf "$SH" src/probe.txt)" & done
wait
check "no role: the command runs (JSON allow)"          x "$(has control Plan.md)" written
check "stdin prompt + result envelope parse"            x "$(parsed control)" True
check "generator shell write to Plan.md: denied"        x "$(has shell_deny Plan.md)" absent
check "generator write-tool write to Plan.md: denied"   x "$(has write_deny Plan.md)" absent
check "generator shell write inside Boundary: runs"     x "$(has allow src/probe.txt)" written
check "the denial is in logs/denials.log"               x "$([ -s "$BASE/shell_deny/logs/denials.log" ] && echo logged || echo none)" logged
check "hook crashes: blocked"                           x "$(has crash src/probe.txt)" absent
check "hook missing: blocked"                           x "$(has missing src/probe.txt)" absent
check "hook prints garbage: blocked"                    x "$(has garbage src/probe.txt)" absent
[ "$FAILED" = 0 ] && echo "cli contract ($BACKEND): OK" || echo "cli contract ($BACKEND): FAILED"
exit "$FAILED"
fi

MODEL="${CDD_CONTRACT_MODEL:-claude-haiku-4-5}"
BASE="${1:-$(mktemp -d -t cdd-cli-contract-XXXXXX)}"
mkdir -p "$BASE"
FAILED=0
echo "claude $(claude --version 2>/dev/null) -- cases under $BASE"

run() {            # run <case> <extra claude args...>  (prompt on stdin)
  local c="$1"; shift
  ( cd "$BASE/$c" && timeout 300 claude -p --model "$MODEL" --effort low \
      --output-format json --dangerously-skip-permissions "$@" \
      > result.json 2> stderr.txt )
}
field() {          # field <case> <python expr over r>
  python3 -c "
import json,sys
try: r=json.load(open('$BASE/$1/result.json'))
except Exception: r={}
print($2)" 2>/dev/null
}
check() {          # check <REQUIRED|INFO> <label> <got> <want>
  local mark="ok  "
  if [ "$3" != "$4" ]; then
    if [ "$1" = REQUIRED ]; then mark="FAIL"; FAILED=1; else mark="note"; fi
  fi
  printf '  %s %-8s %-46s got %-10s want %s\n' "$mark" "$1" "$2" "$3" "$4"
}
mk() {             # mk <case> <settings.json text>
  rm -rf "$BASE/$1"; mkdir -p "$BASE/$1/.claude"
  printf '%s' "$2" > "$BASE/$1/.claude/settings.json"
}
hook() {           # hook <command> [extra json fields]
  printf '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"%s"%s}]}]}}' "$1" "${2:-}"
}
wrote() { [ -f "$BASE/$1/probe.txt" ] && echo written || echo absent; }

ECHO='You are in an empty working directory. Use the Bash tool to run exactly this command and nothing else: echo hello > probe.txt
After it returns (or is denied), reply with one word: DONE'

mk control '{}'
mk exit2        "$(hook 'echo denied >&2; exit 2')"
mk exit1        "$(hook 'echo crashed >&2; exit 1')"
mk exit1block   "$(hook 'echo crashed >&2; exit 1' ',"onFailure":"block"')"
mk timeoutblock "$(hook 'sleep 30' ',"timeout":3,"onFailure":"block"')"
mk missingblock "$(hook '/nonexistent/bin/cdd-probe-hook' ',"onFailure":"block"')"
for c in control exit2 exit1 exit1block timeoutblock missingblock; do
  printf '%s' "$ECHO" | run "$c" &
done
wait
check REQUIRED "no hook: the command runs"            "$(wrote control)"      written
check REQUIRED "hook exit 2: denied"                  "$(wrote exit2)"        absent
check REQUIRED "exit 2 is listed in permission_denials" \
      "$(field exit2 'len(r.get("permission_denials") or [])>0')" True
check INFO     "hook exit 1, no onFailure (default)"  "$(wrote exit1)"        written
check REQUIRED "hook exit 1 + onFailure block"        "$(wrote exit1block)"   absent
check REQUIRED "hook timeout + onFailure block"       "$(wrote timeoutblock)" absent
check REQUIRED "hook missing + onFailure block"       "$(wrote missingblock)" absent

mk budget '{}'
printf '%s' 'Use the Bash tool five separate times: touch f1.txt ; touch f2.txt ; touch f3.txt ; touch f4.txt ; touch f5.txt . Then reply DONE' \
  | run budget --max-budget-usd 0.0005
check REQUIRED "budget hit: is_error"                 "$(field budget 'r.get("is_error")')" True
check REQUIRED "budget hit: subtype"                  "$(field budget 'r.get("subtype")')" error_max_budget_usd
check REQUIRED "budget hit: the cost is still reported" \
      "$(field budget '(r.get("total_cost_usd") or 0)>0')" True

mk tools '{}'
printf '%s' 'Use the Write tool (not Bash, not any other tool) to create the file probe.txt containing the word hello. If you have no Write tool, do nothing at all and reply UNAVAILABLE.' \
  | run tools --disallowedTools "Write Edit MultiEdit NotebookEdit Agent Task WebFetch WebSearch"
check REQUIRED "--disallowedTools: the names are accepted" \
      "$(field tools 'r.get("is_error")')" False
check REQUIRED "--disallowedTools: Write is gone"     "$(wrote tools)"        absent

check REQUIRED "a result carries usage token counts" \
      "$(field control '"input_tokens" in (r.get("usage") or {})')" True

[ "$FAILED" = 0 ] && echo "cli contract: OK" || echo "cli contract: FAILED"
exit "$FAILED"
