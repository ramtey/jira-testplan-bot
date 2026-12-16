#!/usr/bin/env bash
# Read-only snapshot of a shared test account's protected fields (n35), for
# the dispatcher's account guard. Never on the runner's allowlist.
#
#   account-read.sh <base_url> <session_state_file> <match_regex> <field,field,...>
#
# Loads UAT_PLAYWRIGHT and QA_RUNNER_IDP_HOST from qa-runner.env, then runs
# account-read.cjs, which opens the app with the saved session, blocks every
# non-GET request, and prints only the named fields of the profile response
# the app fetches on load as one JSON line.
# Exit: 0 ok · 1 usage · 4 unreachable/no matching response · 5 needs sign-in
set -uo pipefail
set +x
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
[[ $# -eq 4 ]] || { echo '{"ok": false, "error": "usage: account-read.sh <base_url> <state> <match_regex> <fields>"}'; exit 1; }
NODE="$(command -v node || echo /opt/homebrew/bin/node)"
exec "$NODE" "$HERE/account-read.cjs" "$1" "$2" "$3" "$4" "${QA_RUNNER_IDP_HOST:-}" < /dev/null
