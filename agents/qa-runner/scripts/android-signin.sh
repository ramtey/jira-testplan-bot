#!/usr/bin/env bash
# Sign a runner login in to an Android app on the leg's own emulator, or probe
# whether it is signed in (n45). Run by the dispatcher preflight and by
# `testplan uat-preflight <profile> --sign-in`; never on the runner's
# allowlist (the runner settings deny it and Vault).
#
#   android-signin.sh <label> --vault <env>:<mount>:<path> --user-key <KEY> --password-key <KEY>
#                     [--probe] [--dry-run] -- --serial <s> --avd <avd> --package <pkg> [driver options]
#
# Credentials: Vault (vault-safe.sh exec) -> a builtin printf -> pipe -> the
# driver's stdin -> the stdin of `adb shell`. Never argv, a file, a log or
# this script's output. umask 077 and the EXIT trap cover any file a step might
# leave; none is written. The token is checked with `vault-safe.sh <env> check`
# first: an expired, short-lived or unreachable token is exit 6, never refreshed
# (an unattended run must not open a browser login).
#
# The driver (src/uat_mcp/android_signin.py) never reads the UI tree, takes a
# screenshot or records while a browser or sign-in page is in front, and
# submits the password at most once.
#
# Exit: 0 ok · 1 usage · 3 rejected · 4 unreachable/unknown screen
#       5 needs sign-in (--probe) · 6 credentials unavailable (Vault)
set -uo pipefail
set +x
umask 077
WORK=""
trap '[[ -n "$WORK" ]] && rm -rf "$WORK"' EXIT INT TERM HUP

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd -P)"
REPO="$(cd "$HERE/../../.." && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
SESSIONS="${UAT_SESSIONS_DIR:-$HOME/.config/jira-testplan-bot/sessions}"
VAULT_SAFE="${QA_RUNNER_VAULT_SAFE:-$HOME/.agents/skills/vault-secrets/vault-safe.sh}"
PY="${QA_RUNNER_ANDROID_PYTHON:-}"
if [[ -z "$PY" ]]; then
  for c in "$REPO/.venv/bin/python" "$HOME/jira-testplan-bot/.venv/bin/python" "$(command -v python3)"; do
    [[ -x "$c" ]] && { PY="$c"; break; }
  done
fi
usage() { echo "usage: android-signin.sh <label> --vault <env>:<mount>:<path> --user-key K --password-key K [--probe] [--dry-run] -- <driver args>" >&2; exit 1; }

LABEL="${1:-}"; shift 2>/dev/null || usage
[[ "$LABEL" =~ ^[a-z0-9-]+$ ]] || usage
VAULT=""; UKEY=""; PKEY=""; PROBE=0; DRY=0
while [[ $# -gt 0 && "$1" != "--" ]]; do
  case "$1" in
    --vault) VAULT="${2:-}"; shift 2 ;;
    --user-key) UKEY="${2:-}"; shift 2 ;;
    --password-key) PKEY="${2:-}"; shift 2 ;;
    --probe) PROBE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    *) usage ;;
  esac
done
[[ "${1:-}" == "--" ]] || usage
shift
IFS=: read -r VENV VMOUNT VPATH <<< "$VAULT"
[[ "$VENV" =~ ^(npe|prod)$ && "$VMOUNT" =~ ^[A-Za-z0-9_.-]+$ && "$VPATH" =~ ^[A-Za-z0-9_./-]+$ ]] || usage
[[ "$UKEY" =~ ^[A-Za-z0-9_]+$ && "$PKEY" =~ ^[A-Za-z0-9_]+$ ]] || usage
[[ -n "$PY" ]] || { echo "android-signin: no python (set QA_RUNNER_ANDROID_PYTHON)"; exit 1; }

log() { mkdir -p "$SESSIONS" && chmod 700 "$SESSIONS"; printf '%s android %s %s\n' "$(date -u +%FT%TZ)" "$LABEL" "$1" >> "$SESSIONS/signin.log"; }
driver() { PYTHONPATH="$REPO/src" "$PY" -s -m uat_mcp.android_signin "$@"; }

if [[ $PROBE -eq 1 ]]; then
  if [[ $DRY -eq 1 ]]; then echo "dry-run: would probe $LABEL with: $*"; exit 0; fi
  line="$(driver probe "$@" < /dev/null)"; code=$?
  echo "$line"; exit $code
fi

# One token check, shared with every other Vault caller: `vault-safe.sh <env> check`
# never opens a login and prints one line (the TTL, never the token).
# 0 ok · 3 no valid token · 4 unreachable/timed out · 5 TTL too low; all are exit 6 here.
vline="$("$VAULT_SAFE" "$VENV" check </dev/null 2>&1)"; vrc=$?
case $vrc in
  0) ;;
  3) echo "vault: not logged in to $VENV (run vault-safe.sh $VENV login); no sign-in attempted"; log "vault-token"; exit 6 ;;
  4) echo "vault: $VENV unreachable (VPN down?); no sign-in attempted"; log "vault-unreachable"; exit 6 ;;
  5) echo "vault: token for $VENV expires within minutes (run vault-safe.sh $VENV login); no sign-in attempted"; log "vault-ttl-low"; exit 6 ;;
  *) echo "vault: token check failed (exit $vrc: ${vline##*$'\n'}); no sign-in attempted"; log "vault-check-$vrc"; exit 6 ;;
esac
if [[ $DRY -eq 1 ]]; then
  echo "dry-run: would sign $LABEL in from Vault $VENV:$VMOUNT/$VPATH ($UKEY) with: $*"
  exit 0
fi

# PIPESTATUS does not survive $(...), so the statuses travel out on the last line.
# The bash -c script is a literal: its variables expand inside the child only.
# shellcheck disable=SC2016  # the single quotes are deliberate (see above)
out="$("$VAULT_SAFE" "$VENV" exec "$VMOUNT" "$VPATH" TPB_SIGNIN_USER="$UKEY" TPB_SIGNIN_PASS="$PKEY" -- \
         bash -c 'printf "%s\n%s\n" "$TPB_SIGNIN_USER" "$TPB_SIGNIN_PASS"' 2>/dev/null \
       | driver signin "$@"; echo "__codes ${PIPESTATUS[*]}")"
read -r -a codes <<< "${out##*__codes }"
line="${out%__codes *}"; line="${line%$'\n'}"
code=${codes[1]:-4}
if [[ ${codes[0]:-1} -ne 0 && $code -eq 6 ]]; then
  echo "vault: could not read $UKEY/$PKEY at $VMOUNT/$VPATH; no sign-in attempted"; log "vault-unreadable"; exit 6
fi
echo "$line"
log "exit=$code ${line%%:*}"
exit "$code"
