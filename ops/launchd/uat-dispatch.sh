#!/bin/sh
# One UAT dispatcher tick, timestamped for the log. Run by launchd on an
# interval; safe to run by hand.
#
# The `cd` matters: settings read `.env` relative to the working directory.
set -eu

# launchd hands this /usr/bin:/bin:/usr/sbin:/sbin; runner-path.sh adds where
# claude, node, npx, pnpm and idb live (healthcheck.sh checks the same PATH).
# shellcheck source=ops/launchd/runner-path.sh
. "$(dirname "$0")/runner-path.sh"

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO"

printf '\n=== %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')"
exec "$REPO/.venv/bin/testplan" uat-dispatch --once
