#!/bin/sh
# Weekly escaped-bugs run (goal N4, `escaped-bugs --weekly`). launchd starts
# this hourly; it only does work on a weekday between 08:00 and 17:59, and only
# until one run of the window has been SAVED this ISO week (the CLI reads
# `escaped_bug_runs` in Mongo, not a file), so a Mac asleep or off VPN on Monday
# morning catches up on the next hour it is awake.
#
# Read-only against Jira and GitHub (the CLI's usual call budgets); no Slack,
# no Jira writes. A run whose headline numbers missed inputs (Jira returned
# nothing, Bug Lens or the changelog unreadable, GitHub skipped) is NOT saved:
# the script logs an ERROR, notifies at most once a day, and the next hourly
# run tries again.
#
# Settings live outside the repo, in ~/.config/jira-testplan-bot/escaped-bugs.env:
#   ESCAPED_BUGS_PROJECT="SK"
#   ESCAPED_BUGS_SINCE="2026-10-01"   # fixed, so every week's point shares a window
#   ESCAPED_BUGS_OUT="$HOME/uat-walkthroughs/n4-escaped-bugs"
# No config file means not set up on this machine: exit quietly.
# ESCAPED_BUGS_FORCE=1 skips the weekday/hour gate (not the "already this week" check).
set -eu

# launchd hands this /usr/bin:/bin:/usr/sbin:/sbin; the same Homebrew prefix the
# watcher and metrics agents add.
PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH

CONF="$HOME/.config/jira-testplan-bot/escaped-bugs.env"
[ -f "$CONF" ] || exit 0
. "$CONF"

if [ "${ESCAPED_BUGS_FORCE:-}" != "1" ]; then
  day=$(date +%u); hour=$(date +%H)
  [ "$day" -le 5 ] && [ "$hour" -ge 8 ] && [ "$hour" -le 17 ] || exit 0
fi

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO"
PY="$REPO/.venv/bin/python"

printf '\n=== %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')"
if PYTHONPATH=. "$PY" -m src.cli.main escaped-bugs --weekly \
     --project "$ESCAPED_BUGS_PROJECT" --since "$ESCAPED_BUGS_SINCE" --out "$ESCAPED_BUGS_OUT/"; then
  exit 0
fi

echo "ERROR: weekly escaped-bugs run failed; nothing was saved. It will retry hourly."
STAMP="$HOME/.config/jira-testplan-bot/escaped-bugs-last-alert"
today=$(date +%F)
if [ "$(cat "$STAMP" 2>/dev/null || true)" != "$today" ]; then
  "$PY" -c 'from src.app.services.queue_watcher import notify; notify("Escaped-bugs weekly run failed", "Nothing was saved; it will retry hourly. Log: ~/Library/Logs/jira-testplan-escaped-bugs.log")' || true
  echo "$today" > "$STAMP"
fi
exit 1
