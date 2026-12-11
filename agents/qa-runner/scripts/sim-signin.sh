#!/usr/bin/env bash
# Sign a runner login in to an iOS app on the runner's own booted simulator,
# or probe whether it is signed in. Run by the dispatcher preflight (and by Ram
# for the watched first sign-in); never on the runner's allowlist, never from a
# T3 thread (T3 threads drive simulators through device_open only).
#
#   sim-signin.sh <udid> <label> [--bundle-id <id>] [--probe] [--dry-run]
#
# <label> names the Keychain item "tpb-uat:<label>" (keychain-load.sh made it).
# The password goes Keychain -> pipe -> sim_signin.py's stdin -> idb's in-process
# client: never argv, env, a file, a log or this script's output. Never boots,
# erases or installs; the simulator must already be booted. The bundle id
# defaults to QA_RUNNER_IOS_BUNDLE_ID (qa-runner.env); the app's screen markers
# come from QA_RUNNER_IOS_* there too (see sim_signin.py).
#
# Exit: 0 ok · 1 usage · 2 challenge (MFA/extra factor) · 3 rejected
#       4 unreachable/unknown screen · 5 needs sign-in (--probe) · 6 Keychain item or idb missing
set -uo pipefail
set +x

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
SESSIONS="${UAT_SESSIONS_DIR:-$HOME/.config/jira-testplan-bot/sessions}"
PY="${UAT_IDB_PYTHON:-/opt/homebrew/opt/python@3.13/bin/python3.13}"
usage() { echo "usage: sim-signin.sh <udid> <label> [--bundle-id <id>] [--probe] [--dry-run]" >&2; exit 1; }

UDID="${1:-}"; LABEL="${2:-}"; shift 2 2>/dev/null || usage
[[ "$UDID" =~ ^[0-9A-Fa-f-]{36}$ ]] || usage
[[ "$LABEL" =~ ^[a-z0-9-]+$ ]] || usage
BUNDLE="${QA_RUNNER_IOS_BUNDLE_ID:-}"; PROBE=0; DRY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle-id) BUNDLE="${2:-}"; shift 2 ;;
    --probe) PROBE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    *) usage ;;
  esac
done
[[ -n "$BUNDLE" ]] || { echo "sim-signin: pass --bundle-id, or set QA_RUNNER_IOS_BUNDLE_ID in qa-runner.env" >&2; exit 1; }
[[ "$BUNDLE" =~ ^[A-Za-z0-9.-]+$ ]] || usage
SVC="tpb-uat:$LABEL"

log() { mkdir -p "$SESSIONS" && chmod 700 "$SESSIONS"; printf '%s ios %s %s %s\n' "$(date -u +%FT%TZ)" "$LABEL" "$UDID" "$1" >> "$SESSIONS/signin.log"; }

if [[ $PROBE -eq 1 ]]; then
  if [[ $DRY -eq 1 ]]; then echo "dry-run: would probe $BUNDLE on $UDID"; exit 0; fi
  line="$("$PY" -I "$HERE/sim_signin.py" probe "$UDID" "$BUNDLE" < /dev/null)"; code=$?
  echo "$line"; exit $code
fi

ACCT="$(security find-generic-password -s "$SVC" 2>/dev/null | sed -n 's/^ *"acct"<blob>="\(.*\)"$/\1/p')"
[[ -n "$ACCT" ]] || { echo "keychain: no item $SVC (run keychain-load.sh), or the login keychain is locked"; log "keychain-missing"; exit 6; }

if [[ $DRY -eq 1 ]]; then
  echo "dry-run: would sign $SVC (account $ACCT) in to $BUNDLE on $UDID"
  exit 0
fi

# PIPESTATUS does not survive $(...), so the statuses travel out on the last line.
out="$(security find-generic-password -s "$SVC" -w 2>/dev/null \
  | "$PY" -I "$HERE/sim_signin.py" signin "$UDID" "$BUNDLE" "$ACCT"; echo "__codes ${PIPESTATUS[*]}")"
read -r -a codes <<< "${out##*__codes }"
line="${out%__codes *}"; line="${line%$'\n'}"
if [[ ${codes[0]} -ne 0 ]]; then
  echo "keychain: could not read $SVC (locked keychain or access denied)"; log "keychain-unreadable"; exit 6
fi
code=${codes[1]}
echo "$line"
log "exit=$code ${line%%:*}"
exit "$code"
