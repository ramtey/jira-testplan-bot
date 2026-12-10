#!/bin/sh
# Stop and remove the weekly escaped-bugs run.
set -eu
LABEL="com.jira-testplan-bot.escaped-bugs"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Removed $LABEL."
