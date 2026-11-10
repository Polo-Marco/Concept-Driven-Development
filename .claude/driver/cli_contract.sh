#!/usr/bin/env bash
# The Claude Code CLI behaviours the loop driver relies on, exercised
# for real. Maintainer tool: run it after every CLI upgrade and before
# any release that touches claude() or .claude/settings.json.
#
#   ./cli_contract.sh [work-dir]        # default: a fresh mktemp dir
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
