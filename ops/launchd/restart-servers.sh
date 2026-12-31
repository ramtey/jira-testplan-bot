#!/bin/sh
# Restart the backend and frontend LaunchAgents (e.g. after `uv sync` or
# `npm install`, which --reload / Vite HMR don't pick up, or after a push).
#
#   restart-servers.sh [--allow-stale] [--no-pull]
#
# Works on the checkout the LaunchAgents SERVE (the backend plist's
# WorkingDirectory), not the one this script was run from: a fix pushed from a
# worktree is only live once the shared checkout has it. Twice a restart
# served stale code because nobody fast-forwarded that checkout first.
#
# 1. Refuses while a UAT run is live (or when that can't be checked).
# 2. Fetches origin/main and fast-forwards the served checkout when it is on
#    main with no edits to tracked files. Refuses to restart when it can't
#    confirm the checkout is current: behind with tracked edits, not on main,
#    diverged, the fast-forward fails, or the fetch fails (freshness unknown).
# 3. Re-syncs the qa-runner agent (agents/qa-runner/install.sh) on drift.
# 4. Restarts both agents and waits for their health endpoints.
#
# --allow-stale  restart even where step 2 would refuse, and say so loudly.
# --no-pull      emergency restart: skip steps 2 and 3 (no fetch, no install).
#
# Exit: 0 restarted and healthy; 2 bad usage; 3 refused, checkout not
# confirmed current; 4 refused, a UAT run is live or can't be checked;
# 5 restarted but a health check failed. Anything else: launchctl failed.
#
# RESTART_SERVERS_REPO overrides the served checkout (tests);
# RESTART_SERVERS_HEALTH_TIMEOUT is the health wait in seconds (default 90).
# RESTART_SERVERS_REEXECED is set by the script itself: when step 2's
# fast-forward rewrites this file, the shell would carry on with the OLD text,
# so it re-runs the updated file once, with that guard set so it never loops.
set -eu

# Fingerprint of this file before step 2 can rewrite it.
SELF_SUM=$(cksum < "$0" 2>/dev/null) || SELF_SUM=""

ALLOW_STALE=0
NO_PULL=0
for a in "$@"; do
  case "$a" in
    --allow-stale) ALLOW_STALE=1 ;;
    --no-pull) NO_PULL=1 ;;
    -h|--help) sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "usage: restart-servers.sh [--allow-stale] [--no-pull]" >&2; exit 2 ;;
  esac
done

say() { echo "restart-servers: $*"; }
warn() { echo "restart-servers: WARNING: $*" >&2; }

# --- which checkout is served ------------------------------------------------
HERE_REPO="$(cd "$(dirname "$0")/../.." && pwd -P)"
PLIST="$HOME/Library/LaunchAgents/com.jira-testplan-bot.backend.plist"
if [ -n "${RESTART_SERVERS_REPO:-}" ]; then
  REPO=$RESTART_SERVERS_REPO; SOURCE="RESTART_SERVERS_REPO"
elif [ -f "$PLIST" ] && served=$(sed -n '/<key>WorkingDirectory<\/key>/{n;s/.*<string>\(.*\)<\/string>.*/\1/p;}' "$PLIST") \
     && [ -n "$served" ]; then
  REPO=$served; SOURCE="the backend LaunchAgent"
else
  REPO=$HERE_REPO; SOURCE="this script's checkout; no installed backend plist"
fi
[ -d "$REPO" ] || { echo "restart-servers: served checkout $REPO (from $SOURCE) does not exist" >&2; exit 3; }
REPO="$(cd "$REPO" && pwd -P)"
say "served checkout: $REPO (from $SOURCE)"
[ "$REPO" = "$HERE_REPO" ] || say "note: run from $HERE_REPO; checking and restarting $REPO"

# --- 1. never under a live UAT run ---------------------------------------------
# The runner's scripts are symlinked from this checkout, so a pull would also
# change them mid-run.
UAT_PATTERN="uat-dispatch --once|testplan uat-run|claude -p Run the UAT cases"
rc=0; pids=$(pgrep -f "$UAT_PATTERN") || rc=$?
if [ "$rc" -eq 0 ]; then
  echo "restart-servers: REFUSING: a UAT run is live (pid $(echo "$pids" | tr '\n' ' ' | sed 's/ $//')); wait for it to finish" >&2
  exit 4
elif [ "$rc" -ne 1 ]; then
  echo "restart-servers: REFUSING: could not check for a live UAT run (pgrep exit $rc)" >&2
  exit 4
fi

# --- 2. freshness -------------------------------------------------------------
# refuse REASON: exit 3, or with --allow-stale carry on and say so loudly.
refuse() {
  if [ "$ALLOW_STALE" -eq 1 ]; then
    warn "$1"
    warn "--allow-stale given: RESTARTING ANYWAY. The servers may run stale code."
    STALE=1
    return 0
  fi
  echo "restart-servers: REFUSING to restart: $1" >&2
  echo "restart-servers: fix the checkout and re-run, or pass --allow-stale to restart it as it is." >&2
  exit 3
}

STALE=0
if [ "$NO_PULL" -eq 1 ]; then
  warn "--no-pull: did not fetch or fast-forward $REPO, and skipped the qa-runner install check; freshness is UNVERIFIED."
  STALE=1
else
  # Never stop for a password or a host-key prompt: fail, and say freshness is unknown.
  GIT_TERMINAL_PROMPT=0; export GIT_TERMINAL_PROMPT
  if [ -z "${GIT_SSH_COMMAND:-}" ]; then
    GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=20"; export GIT_SSH_COMMAND
  fi
  g() { git -C "$REPO" "$@"; }
  branch=$(g symbolic-ref --quiet --short HEAD 2>/dev/null) || branch=""
  g update-index -q --refresh >/dev/null 2>&1 || true
  dirty=0; g diff-index --quiet HEAD -- 2>/dev/null || dirty=1

  if ! fetch_err=$(g fetch --quiet origin main 2>&1); then
    # A failed fetch says nothing about whether origin moved, so this is not
    # "up to date". Refused like any other unconfirmed state.
    first=$(printf '%s\n' "$fetch_err" | sed -n '/./{p;q;}')
    refuse "git fetch origin main failed in $REPO, so whether it is current is UNKNOWN: it was not checked. git said: ${first:-nothing}"
  else
    counts=$(g rev-list --left-right --count HEAD...origin/main)
    ahead=${counts%%[[:space:]]*}; behind=${counts##*[[:space:]]}
    where="$behind behind, $ahead ahead of origin/main"
    if [ -z "$branch" ] || [ "$branch" != "main" ]; then
      refuse "$REPO is on ${branch:-a detached HEAD}, not main ($where)."
    elif [ "$ahead" -gt 0 ] && [ "$behind" -gt 0 ]; then
      refuse "$REPO main has diverged from origin/main ($where)."
    elif [ "$behind" -gt 0 ] && [ "$dirty" -eq 1 ]; then
      refuse "$REPO has uncommitted edits to tracked files and is $where; it cannot be fast-forwarded."
    elif [ "$behind" -gt 0 ]; then
      old=$(g rev-parse --short HEAD)
      if merge_err=$(g merge --ff-only --quiet origin/main 2>&1); then
        new=$(g rev-parse --short HEAD)
        say "fast-forwarded main $old..$new ($behind commit(s))"
        changed=$(g diff --name-only "$old" "$new" -- uv.lock frontend/package-lock.json)
        if [ -n "$changed" ]; then
          warn "dependencies changed ($(echo "$changed" | tr '\n' ' ' | sed 's/ $//')): run uv sync --frozen and/or npm --prefix frontend ci in $REPO, then restart again."
        fi
        now_sum=$(cksum < "$0" 2>/dev/null) || now_sum=""
        if [ -z "${RESTART_SERVERS_REEXECED:-}" ] && [ -n "$SELF_SUM" ] && [ "$now_sum" != "$SELF_SUM" ]; then
          say "the fast-forward changed this script; re-running the updated $0"
          RESTART_SERVERS_REEXECED=1; export RESTART_SERVERS_REEXECED
          exec sh "$0" "$@"
        fi
      else
        first=$(printf '%s\n' "$merge_err" | sed -n '/./{p;q;}')
        refuse "git merge --ff-only origin/main failed in $REPO ($where): ${first:-no message}"
      fi
    else
      head=$(g rev-parse --short HEAD)
      if [ "$ahead" -gt 0 ]; then
        say "main is $ahead commit(s) ahead of origin/main at $head (unpushed commits are served)"
      else
        say "main is up to date with origin/main at $head"
      fi
      [ "$dirty" -eq 0 ] || warn "$REPO has uncommitted edits to tracked files; they are served as they are."
    fi
  fi

  # --- 3. qa-runner agent install ---------------------------------------------
  # install.sh prints paths and key names only, never values.
  INSTALL="$REPO/agents/qa-runner/install.sh"
  if [ ! -f "$INSTALL" ]; then
    say "qa-runner: no $INSTALL; skipped the install check"
  else
    rc=0; out=$(bash "$INSTALL" --check 2>&1) || rc=$?
    if [ "$rc" -eq 0 ]; then
      say "qa-runner: install is current"
    elif printf '%s\n' "$out" | grep -qE 'differs from a fresh render|is not linked to'; then
      say "qa-runner: install drifted; re-running install.sh"
      printf '%s\n' "$out" | sed 's/^/  /'
      rc=0; out=$(bash "$INSTALL" 2>&1) || rc=$?
      printf '%s\n' "$out" | sed 's/^/  /'
      if [ "$rc" -eq 0 ] && bash "$INSTALL" --check >/dev/null 2>&1; then
        say "qa-runner: install is current after re-sync"
      else
        warn "qa-runner: install.sh did not clear the drift (exit $rc); the runner may use an old prompt or scripts. Check $INSTALL --check (use --force only if no local edits must be kept)."
      fi
    else
      warn "qa-runner: install check could not run (exit $rc): $(printf '%s\n' "$out" | sed -n '/./{p;q;}')"
    fi
  fi
fi

# --- 4. restart + health --------------------------------------------------------
for l in backend frontend; do
  launchctl kickstart -k "gui/$(id -u)/com.jira-testplan-bot.$l"
  say "restarted com.jira-testplan-bot.$l"
done

TIMEOUT=${RESTART_SERVERS_HEALTH_TIMEOUT:-90}
# localhost, not 127.0.0.1: Vite listens on [::1] only, so an IPv4 probe reports a healthy frontend as down.
healthy() { [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$1" 2>/dev/null)" = "200" ]; }
start=$(date +%s); bad=""
while :; do
  bad=""
  healthy http://localhost:8000/health || bad="backend (:8000/health)"
  healthy http://localhost:5173/ || bad="${bad:+$bad, }frontend (:5173)"
  [ -n "$bad" ] || break
  [ $(( $(date +%s) - start )) -lt "$TIMEOUT" ] || break
  sleep 2
done
if [ -n "$bad" ]; then
  echo "restart-servers: not healthy after ${TIMEOUT}s: $bad. Logs: ~/Library/Logs/jira-testplan-backend.log, ~/Library/Logs/jira-testplan-frontend.log" >&2
  exit 5
fi
if [ "$STALE" -eq 1 ]; then
  warn "servers are up, but on a checkout that was NOT confirmed current."
else
  say "backend and frontend are healthy"
fi
