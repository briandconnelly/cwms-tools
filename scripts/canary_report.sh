#!/usr/bin/env bash
# Report the live-CDA canary result on a single tracking issue (#233).
# Called by .github/workflows/live-canary.yml; kept as a script so it can be
# exercised with a stubbed `gh` (tests/canary_report_harness.sh).
#
# Env: CANARY_RESULT (success|failure|cancelled|skipped), RUN_URL, ISSUE_TITLE,
#      GH_REPO/GH_TOKEN (for gh).
#
# Trust: the tracking issue is the open issue whose title matches exactly,
# whose author is the GitHub Actions bot, and whose body carries MARKER. A
# contributor can copy the title but not the author, so cannot capture or
# suppress reports.
#
# State lives in hidden markers on bot comments: the issue starts "failing";
# a recovery comment flips it to "recovered"; the next failure flips it back.
# Comments are posted only on those transitions, so repeated green runs and
# repeated red runs stay quiet. Closing the issue is left to the maintainer.
set -euo pipefail

MARKER='<!-- live-cda-canary -->'
FAILING='<!-- live-cda-canary:state=failing -->'
RECOVERED='<!-- live-cda-canary:state=recovered -->'
BOT_RE='^(app/)?github-actions(\[bot\])?$'

find_issue() {
  # Server-side title search narrows the list; the exact checks run locally.
  gh issue list --state open --limit 1000 --search "\"$ISSUE_TITLE\" in:title" \
    --json number,title,body,author |
    jq -r --arg t "$ISSUE_TITLE" --arg m "$MARKER" --arg re "$BOT_RE" '
      map(select(.title == $t and (.body // "" | contains($m))
                 and (.author.login // "" | test($re))))
      | sort_by(.number) | first | .number // empty'
}

# Sets the global `state` (failing|recovered) for issue $1. Called as a plain
# statement, never inside `if`/`&&`/`$(...)`, so a failed fetch trips `set -e`
# (and pipefail) and fails the job instead of reading as "nothing to report".
state=
load_state() {
  local comments
  comments=$(gh issue view "$1" --json comments)
  state=$(jq -r --arg f "$FAILING" --arg r "$RECOVERED" --arg re "$BOT_RE" '
      [.comments[] | select(.author.login // "" | test($re))
       | if (.body | contains($r)) then "recovered"
         elif (.body | contains($f)) then "failing" else empty end]
      | last // "failing"' <<<"$comments")
}

case "$CANARY_RESULT" in
  success)
    existing=$(find_issue)
    if [ -n "$existing" ]; then
      load_state "$existing"
    fi
    if [ -n "$existing" ] && [ "$state" = "failing" ]; then
      gh issue comment "$existing" --body "Recovered: the live canary passed. Run: $RUN_URL. Close this issue if the failure is resolved.
$RECOVERED"
    fi
    ;;
  failure)
    existing=$(find_issue)
    if [ -z "$existing" ]; then
      gh issue create --title "$ISSUE_TITLE" --body "The scheduled live-CDA canary did not pass. Run: $RUN_URL

The run log has the failing test output; upstream response bodies are intentionally not copied here. A later green run comments on this issue once; closing it is left to the maintainer.
$MARKER
$FAILING"
    else
      load_state "$existing"
    fi
    if [ -n "$existing" ] && [ "$state" = "recovered" ]; then
      gh issue comment "$existing" --body "Failing again. Run: $RUN_URL
$FAILING"
    fi
    ;;
  cancelled | skipped)
    echo "canary result '$CANARY_RESULT': nothing to report"
    ;;
  *)
    echo "unexpected canary result '$CANARY_RESULT'" >&2
    exit 1
    ;;
esac
