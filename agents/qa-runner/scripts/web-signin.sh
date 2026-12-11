#!/usr/bin/env bash
# Sign a runner login in on web and save a Playwright storageState file, or
# probe whether the saved one still works. Run by the dispatcher preflight
# (and by Ram for the watched first sign-in); never on the runner's allowlist.
#
#   web-signin.sh <label> --base-url <url> [--state <file>] [--idp-host <host>] [--probe] [--dry-run]
#
# <label> names the Keychain item "tpb-uat:<label>" (keychain-load.sh made it).
# The password goes Keychain -> pipe -> the node driver's stdin: never argv,
# env, a file, a log or this script's output. Sign-in runs headless with no
# video, trace or screenshot (UAT_SIGNIN_HEADED=1 shows the window for a watched
# run). The session file defaults to
# ~/.config/jira-testplan-bot/sessions/<label>.json (mode 600); point
# UAT_WEB_STORAGE_STATE or Playwright MCP --isolated --storage-state at it.
# The IdP host defaults to QA_RUNNER_IDP_HOST and Playwright to UAT_PLAYWRIGHT
# (both from qa-runner.env).
#
# Exit: 0 ok · 1 usage · 2 challenge (MFA/extra factor) · 3 rejected
#       4 unreachable/unknown page · 5 needs sign-in (--probe) · 6 Keychain item missing/locked
set -uo pipefail
set +x

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
SESSIONS="${UAT_SESSIONS_DIR:-$HOME/.config/jira-testplan-bot/sessions}"
usage() { echo "usage: web-signin.sh <label> --base-url <url> [--state <file>] [--idp-host <host>] [--probe] [--dry-run]" >&2; exit 1; }

LABEL="${1:-}"; shift || true
[[ "$LABEL" =~ ^[a-z0-9-]+$ ]] || usage
BASE=""; STATE=""; IDP="${QA_RUNNER_IDP_HOST:-}"; PROBE=0; DRY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-url) BASE="${2:-}"; shift 2 ;;
    --state) STATE="${2:-}"; shift 2 ;;
    --idp-host) IDP="${2:-}"; shift 2 ;;
    --probe) PROBE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    *) usage ;;
  esac
done
[[ "$BASE" =~ ^https://[A-Za-z0-9.-]+(/.*)?$ ]] || { echo "web-signin: --base-url must be an https URL" >&2; exit 1; }
[[ -n "$IDP" ]] || { echo "web-signin: pass --idp-host, or set QA_RUNNER_IDP_HOST in qa-runner.env" >&2; exit 1; }
[[ "$IDP" =~ ^[A-Za-z0-9.-]+$ ]] || usage
STATE="${STATE:-$SESSIONS/$LABEL.json}"
SVC="tpb-uat:$LABEL"
NODE="$(command -v node || echo /opt/homebrew/bin/node)"

log() { mkdir -p "$SESSIONS" && chmod 700 "$SESSIONS"; printf '%s web %s %s\n' "$(date -u +%FT%TZ)" "$LABEL" "$1" >> "$SESSIONS/signin.log"; }

if [[ $PROBE -eq 1 ]]; then
  if [[ $DRY -eq 1 ]]; then echo "dry-run: would probe $BASE with $STATE (idp $IDP)"; exit 0; fi
  line="$("$NODE" "$HERE/web-signin.cjs" probe "$BASE" "$STATE" "$IDP" < /dev/null)"; code=$?
  echo "$line"; exit $code
fi

# Account (the email) is item metadata, not a secret; -w is never used here
# except inside the pipe below.
ACCT="$(security find-generic-password -s "$SVC" 2>/dev/null | sed -n 's/^ *"acct"<blob>="\(.*\)"$/\1/p')"
[[ -n "$ACCT" ]] || { echo "keychain: no item $SVC (run keychain-load.sh), or the login keychain is locked"; log "keychain-missing"; exit 6; }

if [[ $DRY -eq 1 ]]; then
  echo "dry-run: would sign in $SVC (account $ACCT) at $BASE via $IDP and write $STATE"
  exit 0
fi

mkdir -p "$(dirname "$STATE")"; chmod 700 "$(dirname "$STATE")" 2>/dev/null || true
# PIPESTATUS does not survive $(...), so the statuses travel out on the last line.
out="$(security find-generic-password -s "$SVC" -w 2>/dev/null \
  | "$NODE" "$HERE/web-signin.cjs" signin "$BASE" "$STATE" "$ACCT" "$IDP"; echo "__codes ${PIPESTATUS[*]}")"
read -r -a codes <<< "${out##*__codes }"
line="${out%__codes *}"; line="${line%$'\n'}"
if [[ ${codes[0]} -ne 0 ]]; then
  echo "keychain: could not read $SVC (locked keychain or access denied)"; log "keychain-unreadable"; exit 6
fi
code=${codes[1]}
echo "$line"
log "exit=$code ${line%%:*}"
exit "$code"
