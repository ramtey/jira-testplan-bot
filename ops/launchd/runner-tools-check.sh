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
#   runner-tools-check.sh --print    # dry run: print where each tool resolves;
#                                    # no state file, no notification
#
# The repo (for the testplan-uat-mcp .venv fallback) is the main checkout,
# found through git's common dir, so a run from a linked worktree, which has
# no .venv of its own, does not report a tool as missing that the legs have.
#
# Android legs (n33): when a runner profile names an android_avd, adb and the
# emulator are checked too, and that AVD must exist (`emulator -list-avds`).
#
# Overrides (tests): TPB_STATE_DIR, TPB_DISPATCH_PLIST, TPB_RUNNER_TOOLS,
# TPB_REPO, TPB_PROFILES, TPB_NOTIFY_LOG (see notify.sh).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
# The main checkout: the parent of git's common dir (a linked worktree's
# .git points into the main checkout's). Outside git, the script's own repo.
main_checkout() {
  common=$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common=""
  if [ -n "$common" ] && [ -d "$common" ]; then
    dirname "$common"
  else
    (cd "$HERE/../.." && pwd)
  fi
}
REPO="${TPB_REPO:-$(main_checkout)}"
STATE_DIR="${TPB_STATE_DIR:-$HOME/Library/Application Support/jira-testplan-bot}"
PLIST="${TPB_DISPATCH_PLIST:-$HOME/Library/LaunchAgents/com.jira-testplan-bot.uat-dispatch.plist}"
TOOLS="${TPB_RUNNER_TOOLS:-claude node npx pnpm idb testplan-uat-mcp}"
PROFILES="${TPB_PROFILES:-${UAT_RUNNER_PROFILES_FILE:-$HOME/.config/jira-testplan-bot/uat-runner-profiles.json}}"
# The AVDs Android profiles name (one per line; none when no profile does).
AVDS=""
if [ -f "$PROFILES" ]; then
  AVDS=$(sed -n 's/.*"android_avd"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$PROFILES" | sort -u)
fi
[ -n "$AVDS" ] && TOOLS="$TOOLS adb emulator"
STATE="$STATE_DIR/health-runner-tools"
PRINT=0
[ "${1:-}" = "--print" ] && PRINT=1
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
  # src/uat_mcp/android.tool_path looks in the SDK first: ANDROID_HOME, then
  # Homebrew's android-commandlinetools, then Android Studio's.
  if [ "$tool" = "adb" ] || [ "$tool" = "emulator" ]; then
    sub=platform-tools; [ "$tool" = "emulator" ] && sub=emulator
    for sdk in ${TPB_ANDROID_SDKS:-"${ANDROID_HOME:-}" /opt/homebrew/share/android-commandlinetools "$HOME/Library/Android/sdk"}; do
      if [ -n "$sdk" ] && [ -x "$sdk/$sub/$tool" ]; then where="$sdk/$sub/$tool"; break; fi
    done
  fi
  [ "$PRINT" = 1 ] && printf '%-17s %s\n' "$tool" "${where:-MISSING}"
  [ "$tool" = "emulator" ] && EMULATOR="$where"
  [ -z "$where" ] && missing="${missing:+$missing }$tool"
done
if [ -n "$AVDS" ] && [ -n "${EMULATOR:-}" ]; then
  have=$("$EMULATOR" -list-avds 2>/dev/null || true)
  for avd in $AVDS; do
    if printf '%s\n' "$have" | grep -qx "$avd"; then
      [ "$PRINT" = 1 ] && printf '%-17s %s\n' "avd:$avd" "present"
    else
      [ "$PRINT" = 1 ] && printf '%-17s %s\n' "avd:$avd" "MISSING"
      missing="${missing:+$missing }avd:$avd"
    fi
  done
fi
[ "$PRINT" = 1 ] && printf 'PATH %s\n' "$PATH"

# --print is a dry run: the alert state and the notifier are the health
# agent's, so a check by hand never sends or swallows an alert.
if [ "$PRINT" = 1 ]; then
  [ -n "$missing" ] && echo "missing: $missing"
  [ -z "$missing" ]
  exit
fi

mkdir -p "$STATE_DIR"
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
