# shellcheck shell=sh
# The health agent's notifier: a macOS notification. Sourced by healthcheck.sh
# and runner-tools-check.sh so both alert the same way.
#
# TPB_NOTIFY_LOG (tests): append "subtitle | text" to that file instead.
notify() {
  if [ -n "${TPB_NOTIFY_LOG:-}" ]; then
    printf '%s | %s\n' "$1" "$2" >>"$TPB_NOTIFY_LOG"
    return 0
  fi
  /usr/bin/osascript -e "display notification \"$2\" with title \"Test Plan Bot\" subtitle \"$1\" sound name \"Basso\"" >/dev/null 2>&1 || true
}
