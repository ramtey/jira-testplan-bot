#!/usr/bin/env bash
set -euo pipefail

BOT_URL="${TEST_PLAN_BOT_URL:-http://localhost:8000}"
TICKETS=""
COUNTS=""
PLAN_ID=""
DRY_RUN=0
ACTOR="local_runner"

usage() {
  cat <<'USAGE'
Usage: mark-passed.sh --plan <plan_id> [--dry-run] <id> [<id>...]
       mark-passed.sh --tickets <keys> --counts <h,e,i,r> [--dry-run] <id> [<id>...]   (legacy)

  --plan     520                ask the bot for the plan's progress key. PREFERRED.
  --tickets  SK-2440            single-ticket plan            (legacy, with --counts)
             SK-2440+SK-2441    multi-ticket plan, in plan-generation order
  --counts   4,3,0,7            section sizes: happy_path,edge_cases,integration_tests,regression_checklist
  --dry-run  print the key and merged set, write nothing
  --actor    who produced these passes: local_runner (default: this runner),
             swarm (Swarm's results you are entering) or human (a person's).
             Recorded on each mark, so the results facts can say who tested.

  <id>       <section>:<zero-based-index-within-section>
             sections: happy_path | edge_cases | integration_tests |
                       regression_checklist | covered_by_unit_test

Every case id is printed in the Jira comment, in brackets beside its title —
`**3. [edge_cases:2] Rejects a malformed token 🟡 HIGH [error_handling]**`. Copy
it from there. Do NOT derive it by counting the displayed groups: the comment
shows the edge categories as separate runs of cases while storage interleaves
them, so the second `boundary` case is usually not `edge_cases:1`.

`covered_by_unit_test:<n>` addresses a case an existing unit test already
asserts. Those are optional — they do not count towards the checklist — but they
are markable, for a case you verified live anyway. They are listed at the end of
the comment under "ALREADY COVERED BY UNIT TESTS", numbered in that order.

Prefer --plan. Counting sections by hand is what broke SK-2642: cases flagged
`covered_by_unit_test` are lifted out of the manual checklist, so the UI's key
counts them OUT while a hand count counts them IN. Ten passed cases were written
to SK-2642:4-8-2-7 while the UI polled SK-2642:4-8-1-7 and showed 0/20, with no
error anywhere. --plan asks the bot for the one canonical key instead, and
validates your ids against the plan's own id list rather than against arithmetic.

Unions with the existing set so a QA's earlier checks survive, then PUTs.
Override with TEST_PLAN_BOT_URL.
USAGE
  exit 1
}

IDS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --plan)    PLAN_ID="${2:-}"; shift 2 ;;
    --tickets) TICKETS="${2:-}"; shift 2 ;;
    --counts)  COUNTS="${2:-}";  shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --actor)   ACTOR="${2:-}"; shift 2 ;;
    --bot-url) BOT_URL="${2:-}"; shift 2 ;;
    -h|--help) usage ;;
    -*) echo "Unknown flag: $1" >&2; usage ;;
    *) IDS+=("$1"); shift ;;
  esac
done

[[ -n "$PLAN_ID" || ( -n "$TICKETS" && -n "$COUNTS" ) ]] || usage
[[ "$ACTOR" =~ ^(local_runner|swarm|human)$ ]] || { echo "Error: --actor must be local_runner, swarm or human, got '$ACTOR'" >&2; exit 1; }
[[ ${#IDS[@]} -gt 0 ]] || { echo "Error: no passed IDs given. Nothing to mark." >&2; exit 1; }

if [[ -n "$PLAN_ID" ]]; then
  # The bot owns the key and the id space. It applies the same
  # covered_by_unit_test rule the UI does, so both are right by construction
  # rather than by careful counting.
  [[ "$PLAN_ID" =~ ^[0-9]+$ ]] || { echo "Error: --plan must be a numeric plan id, got '$PLAN_ID'" >&2; exit 1; }
  KEY_RESPONSE=$(curl -sS --max-time 10 -w '\n%{http_code}' "$BOT_URL/plans/$PLAN_ID/progress-key" 2>&1) || {
    echo "Error: cannot reach the Test Plan Bot at $BOT_URL — is it running?" >&2; exit 1; }
  KEY_STATUS=$(printf '%s' "$KEY_RESPONSE" | tail -n1)
  KEY_BODY=$(printf '%s' "$KEY_RESPONSE" | sed '$d')
  if [[ "$KEY_STATUS" != "200" ]]; then
    echo "Error: GET /plans/$PLAN_ID/progress-key returned $KEY_STATUS — is $PLAN_ID a real plan id?" >&2
    printf '%s\n' "$KEY_BODY" >&2
    exit 1
  fi
  KEY=$(printf '%s' "$KEY_BODY" | jq -r '.progress_key')
  # The plan's own id list, one per line. Validating against it beats validating
  # against counts: it covers `covered_by_unit_test:<n>`, which has no section
  # size to be in range of, and it cannot drift from what the UI renders.
  VALID_IDS=$(printf '%s' "$KEY_BODY" | jq -r '.case_ids[]?')
else
  echo "Warning: --counts is hand-counted and cannot account for cases already" >&2
  echo "         covered by unit tests. Prefer --plan <plan_id>." >&2
  [[ "$TICKETS" =~ ^[A-Z][A-Z0-9]*-[0-9]+(\+[A-Z][A-Z0-9]*-[0-9]+)*$ ]] || { echo "Error: --tickets must be KEY-NNNN or KEY-NNNN+KEY-MMMM, got '$TICKETS'" >&2; exit 1; }
  [[ "$COUNTS" =~ ^[0-9]+,[0-9]+,[0-9]+,[0-9]+$ ]] || { echo "Error: --counts must be four comma-separated integers, got '$COUNTS'" >&2; exit 1; }
  IFS=',' read -r C_HAPPY C_EDGE C_INTEG C_REGRESS <<< "$COUNTS"
  KEY="$TICKETS:$C_HAPPY-$C_EDGE-$C_INTEG-$C_REGRESS"
  # No plan to ask, so enumerate the id space from the counts. A plan with
  # covered cases cannot be addressed this way at all — its key carries a fifth
  # number this mode has no way to know.
  VALID_IDS=$(
    for i in $(seq 0 $((C_HAPPY - 1)));   do echo "happy_path:$i"; done
    for i in $(seq 0 $((C_EDGE - 1)));    do echo "edge_cases:$i"; done
    for i in $(seq 0 $((C_INTEG - 1)));   do echo "integration_tests:$i"; done
    for i in $(seq 0 $((C_REGRESS - 1))); do echo "regression_checklist:$i"; done
  )
fi

INVALID=0
for id in "${IDS[@]}"; do
  # `tc-happy_path-0` is the DOM element id the UI puts on the card for
  # anchoring. What it *stores* is `happy_path:0` (toggleTest in
  # TestPlanDisplay.jsx). Writing the tc- form produces a row the UI reads and
  # then matches against nothing — checks that exist in the database and never
  # appear on screen. Reject it with the correction rather than storing it.
  if [[ "$id" =~ ^tc-([a-z_]+)-([0-9]+)$ ]]; then
    echo "Error: '$id' is a DOM element id, not a stored case id. Use '${BASH_REMATCH[1]}:${BASH_REMATCH[2]}'." >&2
    INVALID=1
    continue
  fi
  if [[ ! "$id" =~ ^([a-z_]+):([0-9]+)$ ]]; then
    echo "Error: '$id' is not <section>:<index>" >&2
    INVALID=1
    continue
  fi
  section="${BASH_REMATCH[1]}"
  # A here-string, not a pipe: under pipefail, grep -q closing the pipe early
  # can make printf fail and turn a match into a miss.
  if ! grep -qxF -- "$id" <<< "$VALID_IDS"; then
    SAME_SECTION=$(printf '%s\n' "$VALID_IDS" | grep "^${section}:" | tr '\n' ' ')
    if [[ -z "$SAME_SECTION" ]]; then
      echo "Error: '$id' names a section this plan has no cases in." >&2
      echo "       This plan's ids: $(printf '%s\n' "$VALID_IDS" | tr '\n' ' ')" >&2
    else
      echo "Error: '$id' is not a case in this plan. '$section' has: $SAME_SECTION" >&2
    fi
    INVALID=1
  fi
done
[[ $INVALID -eq 0 ]] || {
  echo "Refusing to write. Every case id is printed in the Jira comment, in" >&2
  echo "brackets beside its title — copy it from there rather than counting." >&2
  exit 1
}

NEW=$(printf '%s\n' "${IDS[@]}" | jq -R . | jq -cs 'unique')

echo "key:  $KEY"
echo "new:  $NEW"

RESPONSE=$(curl -sS --max-time 10 -w '\n%{http_code}' "$BOT_URL/test-plan-progress/$KEY" 2>&1) || {
  echo "Error: cannot reach the Test Plan Bot at $BOT_URL — is it running?" >&2
  exit 1
}
STATUS=$(printf '%s' "$RESPONSE" | tail -n1)
BODY=$(printf '%s' "$RESPONSE" | sed '$d')

# 404 means no progress recorded for this key yet, which is the normal state for
# a plan nobody has checked. It is only alarming in legacy --counts mode, where a
# wrong key looks exactly the same as a fresh one — the reason --plan exists.
if [[ "$STATUS" == "404" ]]; then
  if [[ -z "$PLAN_ID" ]]; then
    echo "Error: no progress exists at '$KEY'. With hand-counted --counts this is" >&2
    echo "       indistinguishable from a wrong key. Re-run with --plan <plan_id>." >&2
    exit 1
  fi
  EXISTING='[]'
elif [[ "$STATUS" != "200" ]]; then
  echo "Error: GET returned $STATUS." >&2
  exit 1
else
  EXISTING=$(printf '%s' "$BODY" | jq -c '.checked_ids // []') || {
    echo "Error: GET body was not the expected JSON shape:" >&2
    printf '%s\n' "$BODY" >&2
    exit 1
  }
fi
echo "existing: $EXISTING"

MERGED=$(jq -cn --argjson a "$EXISTING" --argjson b "$NEW" '$a + $b | unique')
ADDED=$(jq -cn --argjson a "$EXISTING" --argjson b "$NEW" '$b - $a')

echo "added:    $ADDED"
echo "merged:   $MERGED"

if [[ $DRY_RUN -eq 1 ]]; then
  echo "(dry run — nothing written)"
  exit 0
fi

if [[ "$ADDED" == "[]" ]]; then
  echo "Nothing new to write; every ID is already checked."
  exit 0
fi

PUT=$(curl -sS --max-time 10 -w '\n%{http_code}' -X PUT "$BOT_URL/test-plan-progress/$KEY" \
  -H 'Content-Type: application/json' \
  -d "{\"checked_ids\": $MERGED, \"actor\": \"$ACTOR\"}")
PUT_STATUS=$(printf '%s' "$PUT" | tail -n1)
PUT_BODY=$(printf '%s' "$PUT" | sed '$d')

if [[ "$PUT_STATUS" != "200" ]]; then
  echo "Error: PUT returned $PUT_STATUS" >&2
  printf '%s\n' "$PUT_BODY" >&2
  exit 1
fi

echo "PUT 200 — echoed: $(printf '%s' "$PUT_BODY" | jq -c '.checked_ids // .')"
