#!/bin/sh
# Do the UAT runner's tools resolve on the PATH the dispatcher gives its legs?
# Run by healthcheck.sh every minute; safe to run by hand (--print).
#
# The PATH checked is launchd's (the dispatcher plist's EnvironmentVariables
# PATH if it sets one, else launchd's default) plus runner-path.sh, the same
# prefix uat-dispatch.sh applies. Never this shell's PATH: an interactive shell
# finds tools a launchd leg cannot, which is how `brew cleanup` removing
# idb's python (2026-12-11) and a missing pnpm went unnoticed until legs
# failed.
#
# Alerts once when something goes missing (or the missing set changes), once
# when everything is back; a tick with the same state says nothing.
#
#   runner-tools-check.sh            # check, alert on a change
#   runner-tools-check.sh --print    # also print where each tool resolves
#
# Overrides (tests): TPB_STATE_DIR, TPB_DISPATCH_PLIST, TPB_RUNNER_TOOLS,
# TPB_REPO, TPB_NOTIFY_LOG (see notify.sh).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="${TPB_REPO:-$(cd "$HERE/../.." && pwd)}"
STATE_DIR="${TPB_STATE_DIR:-$HOME/Library/Application Support/jira-testplan-bot}"
PLIST="${TPB_DISPATCH_PLIST:-$HOME/Library/LaunchAgents/com.jira-testplan-bot.uat-dispatch.plist}"
TOOLS="${TPB_RUNNER_TOOLS:-claude node npx pnpm idb testplan-uat-mcp}"
STATE="$STATE_DIR/health-runner-tools"
PRINT=0
[ "${1:-}" = "--print" ] && PRINT=1
mkdir -p "$STATE_DIR"
# shellcheck source=ops/launchd/notify.sh
. "$HERE/notify.sh"
now() { date '+%Y-%m-%d %H:%M:%S'; }

base=""
if [ -f "$PLIST" ]; then
  base=$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:PATH' "$PLIST" 2>/dev/null || true)
fi
PATH="${base:-/usr/bin:/bin:/usr/sbin:/sbin}"
# shellcheck source=ops/launchd/runner-path.sh
. "$HERE/runner-path.sh"

missing=""
for tool in $TOOLS; do
  where=$(command -v "$tool" 2>/dev/null || true)
  # uat_run_cmd._mcp_command falls back to the repo's own venv.
  if [ -z "$where" ] && [ "$tool" = "testplan-uat-mcp" ] && [ -x "$REPO/.venv/bin/testplan-uat-mcp" ]; then
    where="$REPO/.venv/bin/testplan-uat-mcp"
  fi
  [ "$PRINT" = 1 ] && printf '%-17s %s\n' "$tool" "${where:-MISSING}"
  [ -z "$where" ] && missing="${missing:+$missing }$tool"
done
[ "$PRINT" = 1 ] && printf 'PATH %s\n' "$PATH"

prev=$(cat "$STATE" 2>/dev/null || true)
if [ "$missing" != "$prev" ]; then
  if [ -n "$missing" ]; then
    echo "$(now) RUNNER TOOLS MISSING on the launchd PATH: $missing"
    notify "UAT runner tools missing" "Not on the launchd PATH: $missing. Every leg needing them fails."
  else
    echo "$(now) RUNNER TOOLS OK again (was missing: $prev)"
    notify "UAT runner tools are back" "Was missing: $prev"
  fi
  printf '%s' "$missing" >"$STATE"
fi
[ -z "$missing" ]
