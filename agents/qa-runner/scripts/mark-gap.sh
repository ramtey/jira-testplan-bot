#!/usr/bin/env bash
set -euo pipefail

# Record one gap result onto the ticket's automatic UAT run (leg "gap").
# Use it instead of mark-passed.sh whenever you were started for a run's gap.
#
#   mark-gap.sh --run 235 --case edge_cases:0 --status passed \
#     --evidence screenshot /path/03-sk3268-large-text.png \
#     --evidence assertion "Title wraps at AX5; no truncation"
#   mark-gap.sh --run 235 --case happy_path:2 --status not_run \
#     --code missing_fixture --detail "needs a broker account with a mixed-case office"
#   mark-gap.sh --run 246 --case happy_path:0 --status passed \
#     --build 03e2983c --build-source "PilotDev built from origin/main" \
#     --evidence screenshot /path/01-sk3280-hp0.png
#   mark-gap.sh --run 251 --case edge_cases:2 --status passed \
#     --evidence screenshot /path/04-sk3343-ec2.png \
#     --backend-check loki_log \
#     --backend-query '{cluster="integ-west", container="orders-api"} |= "order saved"' \
#     --backend-observed '2026-12-22T17:02:11Z INFO order saved id=8812 status=201' \
#     --backend-observed-at 2026-12-22T17:02:11Z
#
#   --run       the run id from gap-list.sh                       (required)
#   --case      a TEST case id from gap-list.sh                   (required)
#   --status    passed | failed | not_run                         (required)
#   --evidence  <kind> <ref-or-text>, repeatable; kinds: screenshot,
#               video_ts, http, log, unit_test (a path/ref) or assertion
#               (text). A pass or failure needs at least one.
#   --backend-check <source>  a backend effect you checked yourself, for a
#               case gap-list.sh / the bot says needs a backend check (else the
#               pass is refused: confirm it, or not_run backend_unchecked).
#               source: loki_log, http_response, api_read or db_row. Needs all of:
#     --backend-query        the LogQL (starting {selector}), endpoint
#                            (method + path or URL) or read (SELECT/find) you ran
#     --backend-observed     what it showed: the log line, status code and
#                            body excerpt, or row values. Not "ok"/"verified"/
#                            "looks good"/"see above": those are refused.
#     --backend-observed-at  when you saw it, RFC 3339 (2026-12-22T17:02:11Z)
#                            or "now"; not in the future, not before the run
#               Non-production only. Emails and tokens are masked before they
#               are kept; don't paste them. With a passed or failed result only.
#               Refused on a case that needs no backend check (use --evidence
#               http|log there). It counts as evidence on its own.
#   --code / --detail   the Not Run code and why (not_run only). Codes:
#               backend_unchecked, blocked_environment, deferred_to_ci,
#               dropped_time_cap, missing_fixture, needs_client_token,
#               no_runner_profile, not_automatable, not_independently_verified,
#               permission_denied (no access or a denied tool/account),
#               plan_changed, pr_not_merged, run_aborted, run_cancelled,
#               waiting_for_build, wrong_build
#   --build     the commit of the build you tested: <sha> or <owner/repo>@<sha>,
#               repeatable (one per repo). Required for a case gap-list.sh
#               shows as "needs a build containing <sha>" (Not Run wrong_build):
#               the bot checks the commit contains the fix and refuses
#               otherwise (build_unproven / build_lacks_fix).
#   --build-source  how that build was made, recorded with it
#               (e.g. "PilotDev built from origin/main")
#   --worker    who tested, shown on the result (default "qa-runner (gap)")
#   --client-id a stable id so a retry is not recorded twice (default:
#               run-case-status-evidence hash)
#   --dry-run   print the JSON, send nothing
#
# Exit: 0 recorded (or already recorded); 1 refused (the bot says why: a case
# the run already covered, one no worker can clear, a run not awaiting review,
# missing evidence, a build not shown to contain the fix, a backend check
# missing a field or saying nothing that was seen); 4 the bot could not be
# asked.

BOT_URL="${TEST_PLAN_BOT_URL:-http://localhost:8000}"
RUN=""; CASE=""; STATUS=""; CODE=""; DETAIL=""; WORKER=""; CLIENT_ID=""; DRY=0
BUILD_SOURCE=""
BK_SOURCE=""; BK_QUERY=""; BK_OBSERVED=""; BK_AT=""; BK_SET=0
EVIDENCE='[]'
BUILDS='[]'

usage() { awk 'NR >= 4 && /^#/ { print; next } NR >= 4 { exit }' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --run)       RUN="${2:-}"; shift 2 ;;
    --case)      CASE="${2:-}"; shift 2 ;;
    --status)    STATUS="${2:-}"; shift 2 ;;
    --code)      CODE="${2:-}"; shift 2 ;;
    --detail)    DETAIL="${2:-}"; shift 2 ;;
    --worker)    WORKER="${2:-}"; shift 2 ;;
    --client-id) CLIENT_ID="${2:-}"; shift 2 ;;
    --build-source) BUILD_SOURCE="${2:-}"; shift 2 ;;
    --backend-check)       BK_SOURCE="${2:-}"; BK_SET=1; shift 2 ;;
    --backend-query)       BK_QUERY="${2:-}"; BK_SET=1; shift 2 ;;
    --backend-observed)    BK_OBSERVED="${2:-}"; BK_SET=1; shift 2 ;;
    --backend-observed-at) BK_AT="${2:-}"; BK_SET=1; shift 2 ;;
    --build)
      b="${2:-}"; shift 2 || { echo "Error: --build needs <sha> or <owner/repo>@<sha>" >&2; exit 1; }
      if [[ "$b" == *@* ]]; then brepo="${b%@*}"; bsha="${b##*@}"; else brepo=""; bsha="$b"; fi
      [[ "$bsha" =~ ^[0-9a-fA-F]{7,40}$ ]] || { echo "Error: --build needs a 7-40 character commit sha, got '$b'" >&2; exit 1; }
      [[ -z "$brepo" || "$brepo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo "Error: --build repo must be owner/repo, got '$brepo'" >&2; exit 1; }
      BUILDS=$(jq -c --arg r "$brepo" --arg c "$bsha" '. + [{commit: $c} + (if $r != "" then {repo: $r} else {} end)]' <<< "$BUILDS") ;;
    --dry-run)   DRY=1; shift ;;
    --evidence)
      [[ $# -ge 3 ]] || { echo "Error: --evidence needs <kind> <ref-or-text>" >&2; exit 1; }
      kind="$2"; val="$3"; shift 3
      [[ "$kind" =~ ^(screenshot|video_ts|http|log|unit_test|assertion)$ ]] || {
        echo "Error: evidence kind must be screenshot, video_ts, http, log, unit_test or assertion, got '$kind'" >&2; exit 1; }
      if [[ "$kind" == "assertion" ]]; then
        EVIDENCE=$(jq -c --arg k "$kind" --arg v "$val" '. + [{kind: $k, text: $v}]' <<< "$EVIDENCE")
      else
        EVIDENCE=$(jq -c --arg k "$kind" --arg v "$val" '. + [{kind: $k, ref: $v}]' <<< "$EVIDENCE")
      fi ;;
    -h|--help) usage ;;
    *) echo "Unknown argument: $1" >&2; usage ;;
  esac
done

[[ "$RUN" =~ ^[0-9]+$ ]] || { echo "Error: --run must be a numeric run id" >&2; exit 1; }
[[ "$CASE" =~ ^[a-z_]+:[0-9]+$ ]] || { echo "Error: --case must be <section>:<index>, as gap-list.sh prints it" >&2; exit 1; }
[[ "$STATUS" =~ ^(passed|failed|not_run)$ ]] || { echo "Error: --status must be passed, failed or not_run" >&2; exit 1; }
BACKEND='null'
if [[ $BK_SET -eq 1 ]]; then
  [[ "$STATUS" != "not_run" ]] || {
    echo "Error: --backend-check goes with a passed or failed result; an effect you could not check is --status not_run --code backend_unchecked" >&2; exit 1; }
  [[ "$BK_SOURCE" =~ ^(loki_log|http_response|api_read|db_row)$ ]] || {
    echo "Error: --backend-check must be loki_log, http_response, api_read or db_row, got '$BK_SOURCE'" >&2; exit 1; }
  for pair in "--backend-query:$BK_QUERY" "--backend-observed:$BK_OBSERVED" "--backend-observed-at:$BK_AT"; do
    flag="${pair%%:*}"; val="${pair#*:}"
    [[ -n "${val//[[:space:]]/}" ]] || { echo "Error: --backend-check needs a non-empty $flag" >&2; exit 1; }
  done
  [[ "$BK_AT" == "now" ]] && BK_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  BACKEND=$(jq -cn --arg s "$BK_SOURCE" --arg q "$BK_QUERY" --arg o "$BK_OBSERVED" --arg t "$BK_AT" \
    '{source: $s, query: $q, observed: $o, observed_at: $t}')
fi
if [[ "$STATUS" == "not_run" ]]; then
  [[ -n "$CODE" && -n "$DETAIL" ]] || { echo "Error: a not_run needs --code and --detail" >&2; exit 1; }
elif [[ "$EVIDENCE" == "[]" && "$BACKEND" == "null" ]]; then
  echo "Error: a $STATUS result needs at least one --evidence (or --backend-check)" >&2; exit 1
fi
if [[ -n "$BUILD_SOURCE" && "$BUILDS" == "[]" ]]; then
  echo "Error: --build-source needs --build <sha>" >&2; exit 1
fi
if [[ "$BUILDS" != "[]" ]]; then
  BUILDS=$(jq -c --arg s "$BUILD_SOURCE" 'map(. + (if $s != "" then {source: $s} else {} end))' <<< "$BUILDS")
fi
if [[ -z "$CLIENT_ID" ]]; then
  BUILD_PART=""; [[ "$BUILDS" != "[]" ]] && BUILD_PART="$BUILDS"
  CLIENT_ID="gap-$RUN-$CASE-$STATUS-$(printf '%s%s%s%s%s' "$EVIDENCE" "$CODE" "$DETAIL" "$BUILD_PART" "$BACKEND" | shasum -a 256 | cut -c1-16)"
fi

PAYLOAD=$(jq -cn --arg c "$CASE" --arg s "$STATUS" --argjson e "$EVIDENCE" --arg id "$CLIENT_ID" \
  --arg w "$WORKER" --arg code "$CODE" --arg detail "$DETAIL" --argjson b "$BUILDS" --argjson bk "$BACKEND" '
  {case_id: $c, status: $s, evidence: $e, client_id: $id}
  + (if $bk != null then {backend_check: $bk} else {} end)
  + (if $w != "" then {worker: $w} else {} end)
  + (if ($b | length) > 0 then {tested_build: $b, observed_build: ($b | map(.commit) | join(", "))} else {} end)
  + (if $s == "not_run" then {not_run: {code: $code, detail: $detail}} else {} end)')

if [[ $DRY -eq 1 ]]; then
  printf '%s\n' "$PAYLOAD"
  echo "(dry run — nothing sent)" >&2
  exit 0
fi

RESPONSE=$(curl -sS --max-time 30 -w '\n%{http_code}' -X POST "$BOT_URL/uat-runs/$RUN/gap/results" \
  -H 'Content-Type: application/json' -d "$PAYLOAD" 2>&1) || {
  echo "UNREACHABLE: cannot reach the Test Plan Bot at $BOT_URL; nothing recorded. Retry the same command." >&2; exit 4; }
CODE_HTTP=$(printf '%s' "$RESPONSE" | tail -n1)
BODY=$(printf '%s' "$RESPONSE" | sed '$d')

if [[ "$CODE_HTTP" == "200" ]]; then
  if [[ "$(printf '%s' "$BODY" | jq -r '.duplicate')" == "true" ]]; then
    echo "already recorded: result $(printf '%s' "$BODY" | jq -r '.result_id') on run $RUN"
  else
    echo "recorded: $CASE $STATUS on run $RUN (result $(printf '%s' "$BODY" | jq -r '.result_id'))"
  fi
  exit 0
fi
ERR=$(printf '%s' "$BODY" | jq -r '.detail.error? // empty' 2>/dev/null || true)
if [[ -z "$ERR" && "$CODE_HTTP" == "404" ]]; then
  echo "UNREACHABLE: $BOT_URL has no gap route; the backend predates it (restart it). Nothing recorded." >&2
  exit 4
fi
echo "REFUSED ($CODE_HTTP ${ERR:-error}): $(printf '%s' "$BODY" | jq -r '.detail.message? // .detail? // .' 2>/dev/null || printf '%s' "$BODY")" >&2
exit 1
