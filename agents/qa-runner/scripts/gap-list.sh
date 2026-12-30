#!/usr/bin/env bash
set -euo pipefail

# The cases a ticket's automatic UAT run left uncovered: the only cases a
# hand-started (gap) qa-runner tests. Results go onto the same run with
# mark-gap.sh, never mark-passed.sh.
#
#   gap-list.sh SK-3268              the ticket's run awaiting review
#   gap-list.sh SK-3268 --run 235    a specific run
#   gap-list.sh SK-3268 --json       the full payload (each case's steps included)
#
# Each line is TEST (a worker can try it), SKIP (a worker cannot clear it:
# unmerged PR, CI-only, plan changed) or MANUAL (manual-only: the plan marks it
# manual, or a gap worker already reported it needs access it lacks; a person
# runs it, never a qa-runner). A TEST line that says "needs a build
# containing <repo>@<sha>" (Not Run wrong_build) is fillable only from a build
# holding that commit: record it with mark-gap.sh --build <sha>.
#
# Exit codes, a contract the runner acts on:
#   0  the run awaits review and has cases to TEST: test exactly those
#   3  nothing for a worker: every case is covered, blocked on something a
#      worker cannot clear, or MANUAL. Run nothing; report the SKIP and MANUAL
#      reasons.
#   4  the bot could not be asked (down, or a backend that predates the route:
#      restart it). Never a reason to test the whole plan instead.
#   5  the run is not awaiting review (still running, or already reviewed):
#      gap results are refused. Wait for awaiting_review, or stop.
#   6  no UAT run for this ticket: there is nothing to fill. Say so; do not
#      start a full parallel run.

BOT_URL="${TEST_PLAN_BOT_URL:-http://localhost:8000}"
KEY="${1:-}"
shift || true
RUN=""; MODE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --run)  RUN="${2:-}"; shift 2 ;;
    --json) MODE="--json"; shift ;;
    *) echo "Usage: gap-list.sh <TICKET-KEY> [--run <run_id>] [--json]" >&2; exit 1 ;;
  esac
done
[[ "$KEY" =~ ^[A-Za-z]+-[0-9]+$ ]] || { echo "Usage: gap-list.sh <TICKET-KEY> [--run <run_id>] [--json]" >&2; exit 1; }
[[ -z "$RUN" || "$RUN" =~ ^[0-9]+$ ]] || { echo "Error: --run must be a numeric run id, got '$RUN'" >&2; exit 1; }

UPKEY=$(printf '%s' "$KEY" | tr '[:lower:]' '[:upper:]')
if [[ -n "$RUN" ]]; then URL="$BOT_URL/uat-runs/$RUN/gap"; else URL="$BOT_URL/tickets/$UPKEY/uat-gap"; fi
RESPONSE=$(curl -sS --max-time 15 -w '\n%{http_code}' "$URL" 2>&1) || {
  echo "UNREACHABLE: cannot reach the Test Plan Bot at $BOT_URL." >&2; exit 4; }
STATUS=$(printf '%s' "$RESPONSE" | tail -n1)
BODY=$(printf '%s' "$RESPONSE" | sed '$d')

if [[ "$STATUS" == "404" ]]; then
  ERR=$(printf '%s' "$BODY" | jq -r '.detail.error? // empty' 2>/dev/null || true)
  if [[ "$ERR" == "no_run" || "$ERR" == "run_not_found" ]]; then
    echo "NO RUN: $(printf '%s' "$BODY" | jq -r '.detail.message')" >&2
    exit 6
  fi
  echo "UNREACHABLE: $BOT_URL has no gap route; the backend predates it (restart it)." >&2
  exit 4
fi
if [[ "$STATUS" != "200" ]] || ! printf '%s' "$BODY" | jq -e '.gap | type == "array"' >/dev/null 2>&1; then
  echo "UNREACHABLE: GET $URL returned $STATUS." >&2
  printf '%s\n' "$BODY" >&2
  exit 4
fi
RUN_KEY=$(printf '%s' "$BODY" | jq -r '.ticket_key')
COVERED=$(printf '%s' "$BODY" | jq -r '[.ticket_key] + (.covered_keys // []) | join(" ")')
if [[ " $COVERED " != *" $UPKEY "* ]]; then
  echo "Error: run $(printf '%s' "$BODY" | jq -r '.run_id') is on $RUN_KEY, not $UPKEY." >&2
  exit 1
fi

if [[ "$MODE" == "--json" ]]; then
  printf '%s\n' "$BODY"
else
  printf '%s' "$BODY" | jq -r '
    "run \(.run_id) · \(.ticket_key) · \(.status) · plan \(.plan_id) v\(.plan_version) · progress key \(.progress_key)",
    "covered \(.covered)/\(.total_cases); TEST \(.worker_case_ids | length); SKIP \(.blocked_case_ids | length); MANUAL \(.manual_case_ids // [] | length)",
    "evidence_dir \(.evidence_dir // "none")",
    (.gap[] | "  \(if ((.capabilities // []) | index("manual-only")) and .worker_can_try then "MANUAL" elif .worker_can_try then "TEST" else "SKIP" end) [\(.id)] \(.title) — \(.code): \(if .needs_build then "needs a build containing \(.needs_build.fix_commits | map("\(.repo)@\(.commit[0:9])") | join(", ")) (mark-gap.sh --build <sha>)" elif ((.capabilities // []) | index("manual-only")) and .worker_can_try then "a person runs it (\(.capability_why["manual-only"] // "manual-only"))" elif .worker_can_try then .detail else .why_not end)\(if .worker_can_try and .backend_check then " · needs a backend check (\(.backend_check.effect // "a server-side effect"); mark-gap.sh --backend-check)" else "" end)")'
fi

if [[ "$(printf '%s' "$BODY" | jq -r '.open')" != "true" ]]; then
  echo "GAP CLOSED: run $(printf '%s' "$BODY" | jq -r '.run_id') is $(printf '%s' "$BODY" | jq -r '.status'); gap results are refused." >&2
  exit 5
fi
if [[ "$(printf '%s' "$BODY" | jq '.worker_case_ids | length')" == "0" ]]; then
  echo "NOTHING FOR A WORKER: every case is covered, blocked on something a worker cannot clear, or manual-only (a person runs it)." >&2
  exit 3
fi
echo "GAP RUN: $(printf '%s' "$BODY" | jq -r '.run_id') — test only: $(printf '%s' "$BODY" | jq -r '.worker_case_ids | join(" ")')" >&2
