#!/usr/bin/env bash
# Exercises scripts/canary_report.sh against a stateful stub `gh` (NOT the
# workflow, NOT the real GitHub API). Run: bash tests/ci/canary_report_harness.sh
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir "$W/bin"
cat > "$W/bin/gh" <<'STUB'
#!/usr/bin/env bash
# state: $S/issues.json (array), $S/comments.json (object number -> array)
S=$STUB_STATE; echo "gh $*" >> "$S/calls.log"
[ "$1 $2" = "issue ${STUB_FAIL:-none}" ] && { echo "HTTP 502" >&2; exit 1; }
[ "$1 $2" = "issue list" ] && { cat "$S/issues.json"; exit 0; }
if [ "$1 $2" = "issue view" ]; then
  jq -c --arg n "$3" '{comments: (.[$n] // [])}' "$S/comments.json"; exit 0; fi
if [ "$1 $2" = "issue comment" ]; then
  n=$3; body=${5}
  jq --arg n "$n" --arg b "$body" '.[$n] = ((.[$n] // []) + [{author:{login:"app/github-actions"},body:$b}])' \
    "$S/comments.json" > "$S/c.tmp" && mv "$S/c.tmp" "$S/comments.json"; exit 0; fi
if [ "$1 $2" = "issue create" ]; then
  title=$4; body=$6
  jq --arg t "$title" --arg b "$body" '. + [{number:(length+100),title:$t,body:$b,author:{login:"app/github-actions"}}]' \
    "$S/issues.json" > "$S/i.tmp" && mv "$S/i.tmp" "$S/issues.json"; exit 0; fi
echo "unstubbed: $*" >&2; exit 99
STUB
chmod +x "$W/bin/gh"
export PATH="$W/bin:$PATH" STUB_STATE="$W" RUN_URL=https://example/run/1 ISSUE_TITLE="Live CDA canary failing"
fails=0
reset() { echo '[]' > "$W/issues.json"; echo '{}' > "$W/comments.json"; : > "$W/calls.log"; }
run() { CANARY_RESULT=$1 bash "$ROOT/scripts/canary_report.sh" > "$W/out" 2>&1; echo $?; }
count() { grep -c "^gh issue $1" "$W/calls.log" || true; }
check() { # name expected actual
  if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected $2, got $3)"; fails=$((fails+1)); fi; }

# 1. contributor-created title collision: must not be adopted; bot issue is created.
reset
echo '[{"number":5,"title":"Live CDA canary failing","body":"<!-- live-cda-canary -->","author":{"login":"mallory"}}]' > "$W/issues.json"
run failure >/dev/null; check "collision: creates own issue" 1 "$(count create)"; check "collision: no comment on spoof" 0 "$(count comment)"
# 1b. same spoof, green run: nothing posted
reset; echo '[{"number":5,"title":"Live CDA canary failing","body":"<!-- live-cda-canary -->","author":{"login":"mallory"}}]' > "$W/issues.json"
run success >/dev/null; check "collision: green posts nothing" 0 "$(count comment)"

# 2. older tracking issue (many other issues listed; ours is old and listed anyway): reused, not duplicated.
reset
jq -n '[range(1;150)|{number:.,title:"other \(.)",body:"",author:{login:"x"}}] + [{number:7,title:"Live CDA canary failing",body:"x\n<!-- live-cda-canary -->\n<!-- live-cda-canary:state=failing -->",author:{login:"app/github-actions"}}]' > "$W/issues.json"
run failure >/dev/null; check "older issue: no duplicate" 0 "$(count create)"; check "older issue: still-failing is quiet" 0 "$(count comment)"

# 3. consecutive green runs after a failure: exactly one Recovered comment.
reset; run failure >/dev/null; check "fail: creates issue" 1 "$(count create)"
run success >/dev/null; run success >/dev/null; run success >/dev/null
check "3 greens: one recovery comment" 1 "$(count comment)"

# 4. failure after recovery: flips back with one comment, then quiet; recovery fires again.
run failure >/dev/null; check "fail after recovery: one comment" 2 "$(count comment)"
run failure >/dev/null; check "2nd consecutive fail quiet" 2 "$(count comment)"
run success >/dev/null; check "recovers again" 3 "$(count comment)"
check "never a second issue" 1 "$(count create)"

# 5. all four job results.
reset
check "result cancelled exit 0" 0 "$(run cancelled)"; check "result skipped exit 0" 0 "$(run skipped)"
check "cancelled/skipped touch nothing" 0 "$(grep -c '^gh issue' "$W/calls.log" || true)"
check "result success (no issue) exit 0" 0 "$(run success)"; check "success w/o issue posts nothing" 0 "$(($(count comment)+$(count create)))"
check "result failure exit 0" 0 "$(run failure)"; check "failure creates" 1 "$(count create)"
check "unknown result exits 1" 1 "$(run weird)"
# 5b. a failed fetch must fail the job, never be read as "nothing to report".
reset; run failure >/dev/null; run success >/dev/null   # issue now "recovered"
: > "$W/calls.log"
check "view 502 on failure: exit non-zero" 1 "$(STUB_FAIL=view run failure | sed 's/^[1-9]$/1/')"
check "view 502 on failure: nothing posted" 0 "$(count comment)"
check "view 502 on success: exit non-zero" 1 "$(STUB_FAIL=view run success | sed 's/^[1-9]$/1/')"
reset
check "list 502 on failure: exit non-zero" 1 "$(STUB_FAIL=list run failure | sed 's/^[1-9]$/1/')"
check "list 502 on failure: no duplicate created" 0 "$(count create)"
check "list 502 on success: exit non-zero" 1 "$(STUB_FAIL=list run success | sed 's/^[1-9]$/1/')"
# 6. body hygiene: created body links the run.
reset; run failure >/dev/null
grep -q 'example/run/1' <<<"$(jq -r '.[0].body' "$W/issues.json")" && echo "PASS body links run" || { echo "FAIL body links run"; fails=$((fails+1)); }
exit $((fails > 0))
