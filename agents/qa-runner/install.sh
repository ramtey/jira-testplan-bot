#!/usr/bin/env bash
# Install the qa-runner Claude Code agent from this repo.
#
#   install.sh [--check] [--force]
#
# 1. Renders qa-runner.md (the template here) into ~/.claude/agents/qa-runner.md,
#    filling each {{KEY}} from qa-runner.env (QA_RUNNER_ENV_FILE, default
#    ~/.config/jira-testplan-bot/qa-runner.env; see qa-runner.env.example).
#    Claude Code cannot expand variables in an agent prompt, so the team's values
#    are written in at install time. A key the file lacks stops the install.
# 2. Symlinks every script in scripts/ (*.sh, *.py, *.cjs) into
#    ~/.claude/agents/qa-runner/scripts/, so the runner's allowlist paths stay
#    the same and edits here take effect at once.
#
# --check  change nothing; exit 1 if the installed prompt differs from a fresh
#          render or a script is not linked here.
# --force  replace a hand-edited prompt or a script that is a regular file
#          (otherwise install refuses, so local edits are never lost silently).
#
# Edit the template here, then re-run install.sh: never edit the rendered file.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
AGENTS="${CLAUDE_AGENTS_DIR:-$HOME/.claude/agents}"
ENV_FILE="${QA_RUNNER_ENV_FILE:-$HOME/.config/jira-testplan-bot/qa-runner.env}"
CHECK=0; FORCE=0
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --force) FORCE=1 ;;
    *) echo "usage: install.sh [--check] [--force]" >&2; exit 1 ;;
  esac
done
[[ -f "$ENV_FILE" ]] || { echo "install: no $ENV_FILE; copy $HERE/qa-runner.env.example there and fill it in" >&2; exit 1; }

MARK="<!-- Rendered from agents/qa-runner/qa-runner.md by install.sh: edit the template in the repo, then re-run install.sh. -->"
RENDERED="$(mktemp)"; trap 'rm -f "$RENDERED"' EXIT
python3 -I - "$HERE/qa-runner.md" "$ENV_FILE" "$MARK" > "$RENDERED" <<'PY'
import os, re, sys
template, env_file, mark = sys.argv[1:4]
values = {}
for raw in open(env_file, encoding="utf-8"):
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    line = line.removeprefix("export ")
    m = re.match(r"^((?:QA_RUNNER|UAT)_[A-Z0-9_]+)=(.*)$", line)
    if not m:
        continue
    key, val = m.groups()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    values[key] = val
text = open(template, encoding="utf-8").read()
missing = sorted({k for k in re.findall(r"\{\{([A-Z0-9_]+)\}\}", text) if k not in values})
if missing:
    sys.exit(f"install: {env_file} lacks {', '.join(missing)} (see qa-runner.env.example)")
text = re.sub(r"\{\{([A-Z0-9_]+)\}\}", lambda m: values[m.group(1)], text)
# The marker goes right after the front matter, which must stay first.
head, sep, body = text.partition("\n---\n")
sys.stdout.write(head + sep + mark + "\n" + body if sep else mark + "\n" + text)
PY

DRIFT=0
DEST_MD="$AGENTS/qa-runner.md"
if [[ -f "$DEST_MD" ]] && cmp -s "$RENDERED" "$DEST_MD"; then
  echo "prompt: $DEST_MD is current"
elif [[ $CHECK -eq 1 ]]; then
  echo "prompt: $DEST_MD differs from a fresh render"; DRIFT=1
elif [[ -L "$DEST_MD" || ( -f "$DEST_MD" && $FORCE -eq 0 && "$(grep -cF -- "$MARK" "$DEST_MD")" == 0 ) ]]; then
  echo "install: $DEST_MD was not written by install.sh (hand-edited or a link); re-run with --force to replace it" >&2
  exit 1
else
  mkdir -p "$AGENTS"
  # mktemp files are 600; the agent prompt is an ordinary 644 file.
  cp "$RENDERED" "$DEST_MD.tmp.$$" && chmod 644 "$DEST_MD.tmp.$$" && mv "$DEST_MD.tmp.$$" "$DEST_MD"
  echo "prompt: rendered to $DEST_MD"
fi

DEST_SCRIPTS="$AGENTS/qa-runner/scripts"
[[ $CHECK -eq 1 ]] || mkdir -p "$DEST_SCRIPTS"
shopt -s nullglob
for src in "$HERE"/scripts/*.sh "$HERE"/scripts/*.py "$HERE"/scripts/*.cjs; do
  name="$(basename "$src")"; dest="$DEST_SCRIPTS/$name"
  if [[ -L "$dest" && "$(readlink "$dest")" == "$src" ]]; then
    continue
  fi
  if [[ $CHECK -eq 1 ]]; then
    echo "script: $dest is not linked to $src"; DRIFT=1; continue
  fi
  if [[ -e "$dest" && ! -L "$dest" && $FORCE -eq 0 ]] && ! cmp -s "$src" "$dest"; then
    echo "install: $dest is a regular file that differs from the repo's; re-run with --force to replace it" >&2
    exit 1
  fi
  ln -sfn "$src" "$dest"
  echo "script: linked $name"
done
exit "$DRIFT"
