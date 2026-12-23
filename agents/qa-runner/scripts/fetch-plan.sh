#!/usr/bin/env bash
set -euo pipefail

# Fetch the plan that counts for a ticket, from the Test Plan Bot's store.
#
#   fetch-plan.sh SK-2325            human-readable summary, one line per case
#   fetch-plan.sh SK-2325 --json     the full payload (steps, preconditions, data)
#
# Which plan counts is the bot's one rule (src/app/services/live_plan.py): the
# ticket's own live plan, else a group plan it hosts, else a group plan it is a
# member of. Other live plans are listed for context, never run.
#
# Exit codes — they mean different things and must be reported differently:
#   0  the counted plan; printed and named (others listed as "also live")
#   2  truly ambiguous: two live plans of the same kind — ask the tester which
#   3  the store answered: nothing is posted, generated or generating for this ticket
#   4  the store could NOT be asked (bot down, 503, bad response) — fall back to
#      the Jira comment and SAY that you did. This is never "no plan".
#   5  PLAN PENDING: a plan is generated but not yet posted, still generating, or
#      held by the watcher for a related ticket ("held for related ticket SK-2
#      until <time>"; it is planned with that ticket, or alone at that time or
#      when the ticket reaches testing). Wait and re-run. Never regenerate,
#      never report "no plan".
#
# With a plan (exit 0 or 2), one more line on stderr says whether the bot has a
# UAT run for the ticket (newest first; it never changes the exit code):
#   UAT run: 275 approved — reviewed through pass-ticket (pass)
#   UAT run: NO RUN (no bot run exists yet)
#   UAT run: UNKNOWN (could not ask the bot: ...)   never read this as "no run"

BOT_URL="${TEST_PLAN_BOT_URL:-http://localhost:8000}"
KEY="${1:-}"
MODE="${2:-}"
[[ "$KEY" =~ ^[A-Za-z]+-[0-9]+$ ]] || { echo "Usage: fetch-plan.sh <TICKET-KEY> [--json]" >&2; exit 1; }

RESPONSE=$(curl -sS --max-time 15 -w '\n%{http_code}' "$BOT_URL/tickets/$KEY/live-plan" 2>&1) || {
  echo "UNREACHABLE: cannot reach the Test Plan Bot at $BOT_URL. Fall back to the Jira comment." >&2; exit 4; }
STATUS=$(printf '%s' "$RESPONSE" | tail -n1)
BODY=$(printf '%s' "$RESPONSE" | sed '$d')

if [[ "$STATUS" == "404" ]]; then
  echo "UNREACHABLE: $BOT_URL has no /tickets/{key}/live-plan route — the backend predates it" >&2
  echo "             (restart uvicorn). Fall back to the Jira comment." >&2
  exit 4
fi
if [[ "$STATUS" != "200" ]] || ! printf '%s' "$BODY" | jq -e '.live_plans | type == "array"' >/dev/null 2>&1; then
  echo "UNREACHABLE: GET /tickets/$KEY/live-plan returned $STATUS. Fall back to the Jira comment." >&2
  printf '%s\n' "$BODY" >&2
  exit 4
fi

# The ticket's newest bot UAT run, as one stderr line. A failed lookup is
# UNKNOWN, never NO RUN: only a 200 with an empty list means no run exists.
uat_run_line() {
  local resp st body
  resp=$(curl -sS --max-time 10 -w '\n%{http_code}' "$BOT_URL/tickets/$KEY/uat-runs" 2>&1) || {
    echo "UAT run: UNKNOWN (could not ask the bot at $BOT_URL; this is not \"no run\")" >&2; return 0; }
  st=$(printf '%s' "$resp" | tail -n1)
  body=$(printf '%s' "$resp" | sed '$d')
  if [[ "$st" != "200" ]] || ! printf '%s' "$body" | jq -e '.runs | type == "array"' >/dev/null 2>&1; then
    echo "UAT run: UNKNOWN (GET /tickets/$KEY/uat-runs returned $st; this is not \"no run\")" >&2; return 0
  fi
  printf '%s' "$body" | jq -r '
    if (.runs | length) == 0 then "UAT run: NO RUN (no bot run exists yet)"
    else .runs[0] | "UAT run: \(.run_id) \(.status)\(if .dry_run then " (dry run)" else "" end)\(if .status_reason then " — \(.status_reason)" else "" end)"
    end' >&2
}

COUNT=$(printf '%s' "$BODY" | jq '.live_plans | length')
# A backend from before the counted-plan rule has no counted_plan_id.
HAS_RULE=$(printf '%s' "$BODY" | jq 'has("counted_plan_id")')
COUNTED=$(printf '%s' "$BODY" | jq -r '.counted_plan_id // empty')

if [[ "$COUNT" == "0" ]]; then
  PENDING=$(printf '%s' "$BODY" | jq -r '.pending.message // empty')
  if [[ -n "$PENDING" ]]; then
    echo "PLAN PENDING for $KEY: $PENDING." >&2
    if [[ "$(printf '%s' "$BODY" | jq -r '.pending.state // empty')" == "held" ]]; then
      echo "             The watcher is holding it on purpose, to plan it with that ticket." >&2
    fi
    echo "             Wait a few minutes and re-run. Do not regenerate; this is not \"no plan\"." >&2
    exit 5
  fi
  echo "NO LIVE PLAN: the store has no plan posted, generated or generating for $KEY." >&2
  exit 3
fi

if [[ "$MODE" == "--json" ]]; then
  printf '%s\n' "$BODY"
else
  printf '%s' "$BODY" | jq -r '
    (.counted_plan_id) as $c |
    .live_plans[] |
    if ($c == null or .plan_id == $c) then
      "plan \(.plan_id) · v\(.version) · \(if .batch then "batch " + (.ticket_keys | join("+")) else "single-ticket" end) · posted \(.posted_at)\(if .plan_id == $c then " · COUNTED (\(.role))" else "" end)",
      "progress key \(.progress_key)",
      (.cases[] | "  [\(.id)]\(if .optional then " (optional)" else "" end) \(.title)"),
      ""
    else
      "also live, not counted: plan \(.plan_id) · v\(.version) · \(.role) · \(.ticket_keys | join("+")) · posted \(.posted_at)"
    end'
fi

uat_run_line

if [[ "$HAS_RULE" == "true" ]]; then
  if [[ -z "$COUNTED" ]]; then
    IDS=$(printf '%s' "$BODY" | jq -r '.ambiguous_plan_ids | map(tostring) | join(", ")')
    echo "AMBIGUOUS: plans $IDS are live and of the same kind; ask the tester which one to run." >&2
    exit 2
  fi
  echo "COUNTED PLAN: $COUNTED ($(printf '%s' "$BODY" | jq -r '.counted_role')) — run this one; its results count for $KEY." >&2
  PENDING=$(printf '%s' "$BODY" | jq -r '.pending.message // empty')
  [[ -z "$PENDING" ]] || echo "NOTE: $PENDING; once posted it replaces plan $COUNTED as the counted plan." >&2
  exit 0
fi
[[ "$COUNT" == "1" ]] || { echo "TWO LIVE PLANS: ask the tester which one to run." >&2; exit 2; }
