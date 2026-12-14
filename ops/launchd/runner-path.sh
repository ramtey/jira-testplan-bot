# shellcheck shell=sh
# The PATH every UAT runner leg gets, sourced by uat-dispatch.sh (which starts
# the legs) and runner-tools-check.sh (which checks the tools resolve on it).
# One copy, so the health check can never check a different PATH than the
# runner gets.
#
# launchd hands agents /usr/bin:/bin:/usr/sbin:/sbin. The runner is `claude`
# (installed under ~/.local/bin by its installer), the results formatter needs
# node, the legs need npx/pnpm (MCP servers, repo playwright) and idb
# (Homebrew), and the simulator needs xcrun (/usr/bin). Without these every
# leg fails with "command not found" and nothing says why.
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH
