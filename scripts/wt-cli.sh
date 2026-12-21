#!/usr/bin/env bash
# Run a bot command from THIS checkout (usually a git worktree) with the main
# checkout's venv, and refuse if Python would import the bot from anywhere else.
#
#   scripts/wt-cli.sh testplan <args>            # the CLI (src.cli.main)
#   scripts/wt-cli.sh testplan-mcp|testplan-uat-mcp
#   scripts/wt-cli.sh scripts/foo.py <args>      # a .py file inside this checkout
#   scripts/wt-cli.sh -m pytest -q               # a module
#   scripts/wt-cli.sh -c 'import src.app; ...'   # inline code
#
# Why: a worktree has no .venv, and the main venv's editable install points at
# the main checkout. `python -c` from the main checkout, or a console script
# like .venv/bin/testplan, silently runs the main checkout's code instead of
# the worktree's. This sets PYTHONPATH=$WT:$WT/src, runs from $WT, and checks
# where `src` (a namespace package), src.app, src.cli and top-level `app`
# resolve before running anything.
#
# ENV: WT_CLI_VENV  venv to use (default: $HOME/jira-testplan-bot/.venv)
#      WT_CLI_ENV   .env to link into a worktree that has none
#                   (default: $HOME/jira-testplan-bot/.env)
# Exit: 2 usage/no venv · 3 the bot would import from outside this checkout ·
#       otherwise the command's own exit code.
set -euo pipefail

usage() { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
[[ $# -ge 1 ]] || usage
case "$1" in -h|--help) usage ;; esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
WT="$(git -C "$HERE" rev-parse --show-toplevel 2>/dev/null)" || { echo "wt-cli: $HERE is not in a git checkout" >&2; exit 2; }
WT="$(cd "$WT" && pwd -P)"
VENV="${WT_CLI_VENV:-$HOME/jira-testplan-bot/.venv}"
PY="$VENV/bin/python"
[[ -x "$PY" ]] || { echo "wt-cli: no python at $PY (set WT_CLI_VENV to the bot's venv)" >&2; exit 2; }

# Build the python argv; a .py file's own directory becomes sys.path[0].
FIRST_PATH=""
case "$1" in
  testplan)          shift; set -- -m src.cli.main "$@" ;;
  testplan-mcp)      shift; set -- -c 'import sys; from src.mcp_server.server import main; sys.exit(main())' "$@" ;;
  testplan-uat-mcp)  shift; set -- -c 'import sys; from src.uat_mcp.server import main; sys.exit(main())' "$@" ;;
  -m|-c)             [[ $# -ge 2 ]] || usage ;;
  -*)                echo "wt-cli: unsupported option $1 (use -m, -c, a .py file or testplan)" >&2; exit 2 ;;
  *.py)
    f="$1"; shift
    if [[ "$f" != /* ]]; then
      if [[ -e "$f" ]]; then f="$PWD/$f"; else f="$WT/$f"; fi
    fi
    [[ -f "$f" ]] || { echo "wt-cli: no such file: $f" >&2; exit 2; }
    f="$(cd "$(dirname "$f")" && pwd -P)/$(basename "$f")"
    case "$f" in
      "$WT"/*) ;;
      *) echo "wt-cli: refusing $f: it is outside this checkout ($WT)" >&2; exit 3 ;;
    esac
    FIRST_PATH="$(dirname "$f")"
    set -- "$f" "$@" ;;
  *) echo "wt-cli: unknown command $1 (use testplan, testplan-mcp, testplan-uat-mcp, -m, -c or a .py file)" >&2; exit 2 ;;
esac

export PYTHONPATH="$WT:$WT/src"
cd "$WT"

# Settings read ".env" relative to cwd, and a worktree has none, so live reads
# from a worktree silently ran with empty settings. Link the main checkout's
# (gitignored) .env in; never overwrite a worktree's own.
MAIN_ENV="${WT_CLI_ENV:-$HOME/jira-testplan-bot/.env}"
if [[ ! -e "$WT/.env" && -f "$MAIN_ENV" && "$(cd "$(dirname "$MAIN_ENV")" && pwd -P)" != "$WT" ]]; then
  ln -s "$MAIN_ENV" "$WT/.env"
fi

# The guard: find_spec imports only the (code-free) namespace package `src`,
# never src.app or src.cli themselves, so nothing of the bot runs here.
# -c puts cwd ($WT) first on sys.path; a .py target puts its own dir first.
if ! problem="$(WT_CLI_ROOT="$WT" WT_CLI_FIRST="$FIRST_PATH" "$PY" -c '
import importlib.util, os, sys
first = os.environ["WT_CLI_FIRST"]
if first:
    sys.path[0] = first
root = os.environ["WT_CLI_ROOT"]
def under(p):
    p = os.path.realpath(p)
    return p == root or p.startswith(root + os.sep)
bad = []
try:
    import src
    portions = list(getattr(src, "__path__", [])) or [os.path.dirname(src.__file__ or "")]
    if not under(portions[0]):
        bad.append(f"src -> {portions[0]}")
except ImportError:
    bad.append("src is not importable")
for name, required in (("src.app", True), ("src.cli", True), ("app", False)):
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    if spec is None or not spec.origin:
        if required:
            bad.append(f"{name} is not importable")
        continue
    if not under(spec.origin):
        bad.append(f"{name} -> {spec.origin}")
print("; ".join(bad))
sys.exit(1 if bad else 0)
')"; then
  echo "wt-cli: refusing to run: the bot would not import from $WT (${problem:-guard failed})" >&2
  exit 3
fi

exec "$PY" "$@"
