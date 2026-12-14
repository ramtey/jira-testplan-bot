#!/usr/bin/env bash
set -euo pipefail

# Make a git worktree of this repo runnable, then print the scratch-stack
# commands. A T3/agent worktree starts without .venv, .env and
# frontend/node_modules, so tests and live checks fail until they are linked.
#
#   scripts/worktree-scratch.sh [main checkout]   # default: the repo's main worktree
#   scripts/worktree-scratch.sh --unlink          # remove the links again (before committing)
#
# Links are symlinks into the main checkout (all three are gitignored, so they
# never get committed). Existing real files or directories are left alone.
# The scratch stack runs on 8123 (API) and 5199 (vite), never on the
# launchd servers' 8000/5173. It talks to the real database: GETs only.

LINKS=(.venv .env frontend/node_modules)
HERE="$(git rev-parse --show-toplevel)"

if [[ "${1:-}" == "--unlink" ]]; then
  for p in "${LINKS[@]}"; do
    if [[ -L "$HERE/$p" ]]; then rm "$HERE/$p"; echo "unlinked $p"; fi
  done
  exit 0
fi

MAIN="${1:-$(git worktree list --porcelain | awk '/^worktree /{print $2; exit}')}"
MAIN="$(cd "$MAIN" && pwd -P)"
if [[ "$MAIN" == "$(cd "$HERE" && pwd -P)" ]]; then
  echo "This is the main checkout ($MAIN); nothing to link."
else
  for p in "${LINKS[@]}"; do
    src="$MAIN/$p"; dst="$HERE/$p"
    if [[ ! -e "$src" ]]; then echo "skip $p: not in $MAIN"; continue; fi
    if [[ -L "$dst" ]]; then echo "ok   $p (already linked)"; continue; fi
    if [[ -e "$dst" ]]; then echo "keep $p (a real one exists here)"; continue; fi
    mkdir -p "$(dirname "$dst")"
    ln -s "$src" "$dst"
    echo "link $p -> $src"
  done
fi

cat <<EOF

Tests:
  cd $HERE && PYTHONPATH=src .venv/bin/python -m pytest -q

Scratch stack (leaves the launchd servers on 8000/5173 alone; real DB, so read only):
  cd $HERE && FRONTEND_ORIGINS='["http://localhost:5199"]' PYTHONPATH=. .venv/bin/uvicorn src.app.main:app --port 8123
  cd $HERE/frontend && VITE_API_URL=http://localhost:8123 npx vite --port 5199
  open http://localhost:5199/?key=SK-XXXX

Before committing:
  scripts/worktree-scratch.sh --unlink
EOF
